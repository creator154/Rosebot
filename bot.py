import os
import re
import html
import sqlite3
from contextlib import contextmanager
import logging
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ChatPermissions
)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

# -------------------- CONFIG --------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "bot_data.db")
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
CHECK_EVERY_SECONDS = int(os.getenv("CHECK_EVERY_SECONDS", "15"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "GroupMannagebot").lstrip("@")
DEVELOPER_USERNAME = os.getenv("DEVELOPER_USERNAME", "HeySumit").lstrip("@")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

tz = ZoneInfo(TIMEZONE)
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("group-management-bot")

# -------------------- DATABASE --------------------

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

class PostgresAdapter:
    """Small adapter so the existing queries work with SQLite-style ? placeholders."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        return self.connection.execute(sql.replace("?", "%s"), params)

    def commit(self):
        self.connection.commit()

@contextmanager
def db():
    """Open a short-lived SQLite or PostgreSQL connection."""
    if DATABASE_URL:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("PostgreSQL selected but psycopg is missing. Install requirements.txt") from exc
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        try:
            with conn:
                yield PostgresAdapter(conn)
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(DATABASE_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

def init_db():
    if DATABASE_URL:
        schema = [
            "CREATE TABLE IF NOT EXISTS schedules (id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, start_time TEXT NOT NULL, end_time TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS group_settings (chat_id BIGINT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0, can_send_messages INTEGER NOT NULL DEFAULT 1, can_send_media INTEGER NOT NULL DEFAULT 1, can_send_polls INTEGER NOT NULL DEFAULT 1, can_add_web_page_previews INTEGER NOT NULL DEFAULT 1, antilink INTEGER NOT NULL DEFAULT 0, welcome INTEGER NOT NULL DEFAULT 1, rules TEXT NOT NULL DEFAULT '')",
            "CREATE TABLE IF NOT EXISTS warnings (chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id))",
            "CREATE TABLE IF NOT EXISTS filters (chat_id BIGINT NOT NULL, keyword TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(chat_id,keyword))",
            "CREATE TABLE IF NOT EXISTS notes (chat_id BIGINT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY(chat_id,name))",
        ]
        with db() as con:
            for statement in schema:
                con.execute(statement)
    else:
        with db() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                start_time TEXT NOT NULL, end_time TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS group_settings (
                chat_id INTEGER PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0,
                can_send_messages INTEGER NOT NULL DEFAULT 1,
                can_send_media INTEGER NOT NULL DEFAULT 1,
                can_send_polls INTEGER NOT NULL DEFAULT 1,
                can_add_web_page_previews INTEGER NOT NULL DEFAULT 1,
                antilink INTEGER NOT NULL DEFAULT 0, welcome INTEGER NOT NULL DEFAULT 1,
                rules TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS warnings (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS filters (
                chat_id INTEGER NOT NULL, keyword TEXT NOT NULL, response TEXT NOT NULL,
                PRIMARY KEY(chat_id,keyword)
            );
            CREATE TABLE IF NOT EXISTS notes (
                chat_id INTEGER NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL,
                PRIMARY KEY(chat_id,name)
            );
            """)

def ensure_group(chat_id):
    with db() as con:
        con.execute("INSERT INTO group_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING", (chat_id,))
        con.commit()

def get_setting(chat_id, key, default=None):
    ensure_group(chat_id)
    with db() as con:
        row = con.execute(f"SELECT {key} FROM group_settings WHERE chat_id=?", (chat_id,)).fetchone()
        return row[key] if row else default

def set_setting(chat_id, key, value):
    allowed = {
        "paused", "can_send_messages", "can_send_media",
        "can_send_polls", "can_add_web_page_previews", "antilink",
        "welcome", "rules"
    }
    if key not in allowed:
        raise ValueError("Invalid setting")
    ensure_group(chat_id)
    with db() as con:
        con.execute(f"UPDATE group_settings SET {key}=? WHERE chat_id=?", (value, chat_id))
        con.commit()

# -------------------- COMMON HELPERS --------------------

def is_group(update):
    chat = update.effective_chat
    return bool(chat and chat.type in ("group", "supergroup"))

async def reply(update, text, **kwargs):
    msg = update.effective_message
    if msg:
        await msg.reply_text(text, **kwargs)

async def is_admin(update, context, require_bot_admin=False):
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        ok = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        if not ok:
            await reply(update, "Only group admins can use this command.")
            return False
        if require_bot_admin:
            bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
            if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                await reply(update, "Please make me an admin first.")
                return False
        return True
    except TelegramError:
        await reply(update, "I couldn't verify admin permissions.")
        return False

async def target_user(update, context):
    msg = update.effective_message
    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        return msg.reply_to_message.from_user
    if context.args:
        arg = context.args[0]
        if arg.isdigit():
            try:
                return await context.bot.get_chat(int(arg))
            except TelegramError:
                pass
        if arg.startswith("@"):
            try:
                return await context.bot.get_chat(arg)
            except TelegramError:
                pass
    await reply(update, "Reply to a user's message or provide their numeric user ID.")
    return None

def parse_clock(value):
    value = value.strip().upper().replace(" ", "")
    for fmt in ("%H:%M", "%I:%M%p", "%I%p"):
        try:
            return datetime.strptime(value, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError("Use HH:MM or 05:30PM format.")

def display_clock(value):
    return datetime.strptime(value, "%H:%M").strftime("%I:%M %p")

def time_is_open(now, start, end):
    current = now.strftime("%H:%M")
    if start == end:
        return True
    if start < end:
        return start <= current < end
    return current >= start or current < end

def get_schedules(chat_id):
    with db() as con:
        return con.execute(
            "SELECT id,start_time,end_time FROM schedules WHERE chat_id=? ORDER BY id",
            (chat_id,)
        ).fetchall()

def scheduled_open(chat_id, now):
    if get_setting(chat_id, "paused", 0):
        return None
    rows = get_schedules(chat_id)
    if not rows:
        return None
    return any(time_is_open(now, r["start_time"], r["end_time"]) for r in rows)

def build_permissions(chat_id, opened):
    if opened:
        return ChatPermissions(
            can_send_messages=bool(get_setting(chat_id, "can_send_messages", 1)),
            can_send_audios=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_documents=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_photos=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_videos=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_video_notes=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_voice_notes=bool(get_setting(chat_id, "can_send_media", 1)),
            can_send_polls=bool(get_setting(chat_id, "can_send_polls", 1)),
            can_send_other_messages=bool(get_setting(chat_id, "can_send_media", 1)),
            can_add_web_page_previews=bool(get_setting(chat_id, "can_add_web_page_previews", 1)),
        )
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )

async def apply_group_state(context, chat_id, opened, announce=False):
    try:
        await context.bot.set_chat_permissions(
            chat_id=chat_id,
            permissions=build_permissions(chat_id, opened),
            use_independent_chat_permissions=True
        )
        if announce:
            await context.bot.send_message(
                chat_id,
                "🟢 Group Open Now!" if opened else "🔒 Group Locked Now!"
            )
    except TelegramError as exc:
        log.warning("Could not sync chat %s: %s", chat_id, exc)

async def scheduler(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(tz)
    with db() as con:
        chats = con.execute("SELECT DISTINCT chat_id FROM schedules").fetchall()
    for row in chats:
        chat_id = row["chat_id"]
        expected = scheduled_open(chat_id, now)
        if expected is None:
            continue
        previous = context.application.bot_data.setdefault("schedule_states", {}).get(chat_id)
        # Reapply periodically so a manual permission change does not permanently desync schedule.
        last_sync = context.application.bot_data.setdefault("schedule_sync", {}).get(chat_id)
        current_ts = now.timestamp()
        if previous != expected or last_sync is None or current_ts - last_sync >= 300:
            await apply_group_state(context, chat_id, expected, announce=(previous is not None and previous != expected))
            context.application.bot_data["schedule_states"][chat_id] = expected
            context.application.bot_data["schedule_sync"][chat_id] = current_ts

# -------------------- START / HELP --------------------

HELP_TEXT = """🤖 GROUP MANAGEMENT BOT — HELP

⏰ AUTO SCHEDULE
/addtime 06:00 22:00 — Add daily open/lock timing
/deltime 1 — Delete a schedule by ID
/schedule — View schedules
/status — Check schedule status
/pause — Pause auto schedule
/resume — Resume auto schedule

🔒 GROUP CONTROL
/lock — Lock group
/unlock — Unlock group
/purge — Delete replied message and messages after it
/del — Delete replied message

🛡️ MODERATION
/ban — Ban a member
/unban USER_ID — Unban by user ID
/mute — Mute a member
/unmute — Unmute a member
/kick — Remove a member
/warn — Give a warning
/warnings — View a member's warnings
/resetwarns — Reset warnings

👮 ADMIN TOOLS
/promote — Promote a member
/demote — Remove admin rights
/admins — List group admins
/pin — Pin replied message
/unpin — Unpin message
/id — Show user and group IDs

⚙️ GROUP SETTINGS
/settings — View settings
/set messages|media|polls|links on|off — Configure permissions
/antilink on|off — Toggle link protection
/rules — View rules
/setrules TEXT — Set rules
/welcome on|off — Toggle welcome messages

📝 FILTERS & NOTES
/filter keyword | response — Add a keyword filter
/stopfilter keyword — Remove a filter
/filters — List filters
/save name | content — Save a note
/get name — Get a note
/notes — List notes

/start — Start bot
/help — Show this help

Commands also support ! prefix (example: !help).
Make me an admin and grant required permissions.
"""

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🤖 <b>GROUP MANAGEMENT BOT</b>\n\n"
        "One Bot. Complete Group Management.\n"
        "⏰ Smart Auto Schedule\n"
        "🛡️ Powerful Moderation\n"
        "👥 Multi-Group Management\n"
        "⚙️ Advanced Admin Tools\n\n"
        "Manage Everything. Automate Everything.\n\n"
        "Use /help to explore all commands and features."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Me to Your Group",
                              url=f"https://t.me/{BOT_USERNAME}?startgroup=true")],
        [
            InlineKeyboardButton("Developer", url=f"https://t.me/{DEVELOPER_USERNAME}"),
            InlineKeyboardButton("Information", callback_data="show_help")
        ]
    ])
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=keyboard
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply(update, HELP_TEXT)

async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "show_help":
        await query.message.reply_text(HELP_TEXT)

# -------------------- SCHEDULE COMMANDS --------------------

async def addtime(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    if not await is_admin(update, context, True):
        return
    if len(context.args) != 2:
        return await reply(update, "Usage: /addtime 06:00 22:00")
    try:
        start_t, end_t = map(parse_clock, context.args)
    except ValueError as exc:
        return await reply(update, str(exc))
    with db() as con:
        cur = con.execute(
            "INSERT INTO schedules(chat_id,start_time,end_time) VALUES(?,?,?) RETURNING id",
            (update.effective_chat.id, start_t, end_t)
        )
        schedule_id = cur.fetchone()["id"]
        con.commit()
    ensure_group(update.effective_chat.id)
    await reply(update, f"Schedule #{schedule_id}: {display_clock(start_t)} – {display_clock(end_t)} added.\nGroup will remain OPEN during this time.")

async def deltime(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    if not await is_admin(update, context):
        return
    if not context.args or not context.args[0].isdigit():
        return await reply(update, "Usage: /deltime SCHEDULE_ID")
    with db() as con:
        cur = con.execute(
            "DELETE FROM schedules WHERE id=? AND chat_id=?",
            (int(context.args[0]), update.effective_chat.id)
        )
        con.commit()
    await reply(update, "Schedule deleted." if cur.rowcount else "Schedule not found.")

async def schedule_list(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    rows = get_schedules(update.effective_chat.id)
    if not rows:
        return await reply(update, "No schedules added yet.")
    lines = ["⏰ GROUP SCHEDULES"]
    for r in rows:
        lines.append(f"#{r['id']} — {display_clock(r['start_time'])} to {display_clock(r['end_time'])}")
    await reply(update, "\n".join(lines))

async def status(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    rows = get_schedules(update.effective_chat.id)
    if not rows:
        return await reply(update, "No schedule configured.")
    paused = get_setting(update.effective_chat.id, "paused", 0)
    opened = scheduled_open(update.effective_chat.id, datetime.now(tz))
    state = "PAUSED" if paused else ("OPEN" if opened else "LOCKED")
    await reply(update, f"Schedule status: {state}\nTimezone: {TIMEZONE}")

async def pause(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    set_setting(update.effective_chat.id, "paused", 1)
    await reply(update, "Auto schedule paused.")

async def resume(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    set_setting(update.effective_chat.id, "paused", 0)
    await reply(update, "Auto schedule resumed.")

# -------------------- LOCK / UNLOCK --------------------

async def lock_group(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    await apply_group_state(context, update.effective_chat.id, False)
    await reply(update, "Group locked.")

async def unlock_group(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    await apply_group_state(context, update.effective_chat.id, True)
    await reply(update, "Group unlocked.")

async def delete_message(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    msg = update.effective_message
    if not msg.reply_to_message:
        return await reply(update, "Reply to a message to delete it.")
    try:
        await msg.reply_to_message.delete()
        await msg.delete()
    except TelegramError as exc:
        await reply(update, f"Couldn't delete message: {exc}")

async def purge(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    msg = update.effective_message
    if not msg.reply_to_message:
        return await reply(update, "Reply to the first message you want to purge.")
    start_id = msg.reply_to_message.message_id
    end_id = msg.message_id
    if end_id - start_id > 100:
        return await reply(update, "Purge is limited to the latest 100 messages per command.")
    deleted = 0
    for mid in range(start_id, end_id + 1):
        try:
            await context.bot.delete_message(update.effective_chat.id, mid)
            deleted += 1
        except TelegramError:
            pass
    notice = await context.bot.send_message(update.effective_chat.id, f"Deleted {deleted} messages.")
    await asyncio.sleep(4)
    try:
        await notice.delete()
    except TelegramError:
        pass

# -------------------- MEMBER MODERATION --------------------

async def ban(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} banned.")
    except TelegramError as exc:
        await reply(update, f"Ban failed: {exc}")

async def unban(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    if not context.args or not context.args[0].isdigit():
        return await reply(update, "Usage: /unban USER_ID")
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, int(context.args[0]), only_if_banned=True)
        await reply(update, "User unbanned.")
    except TelegramError as exc:
        await reply(update, f"Unban failed: {exc}")

async def mute(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=False, can_send_audios=False,
                            can_send_documents=False, can_send_photos=False,
                            can_send_videos=False, can_send_video_notes=False,
                            can_send_voice_notes=False, can_send_polls=False,
                            can_send_other_messages=False)
        )
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} muted.")
    except TelegramError as exc:
        await reply(update, f"Mute failed: {exc}")

async def unmute(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id, user.id,
            ChatPermissions(can_send_messages=True, can_send_audios=True,
                            can_send_documents=True, can_send_photos=True,
                            can_send_videos=True, can_send_video_notes=True,
                            can_send_voice_notes=True, can_send_polls=True,
                            can_send_other_messages=True, can_add_web_page_previews=True)
        )
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} unmuted.")
    except TelegramError as exc:
        await reply(update, f"Unmute failed: {exc}")

async def kick(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await context.bot.unban_chat_member(update.effective_chat.id, user.id)
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} removed.")
    except TelegramError as exc:
        await reply(update, f"Kick failed: {exc}")

async def warn(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    with db() as con:
        con.execute("""INSERT INTO warnings(chat_id,user_id,count) VALUES(?,?,1)
                    ON CONFLICT(chat_id,user_id) DO UPDATE SET count=count+1""",
                    (update.effective_chat.id, user.id))
        row = con.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
                          (update.effective_chat.id, user.id)).fetchone()
        con.commit()
    await reply(update, f"Warning issued to {html.escape(getattr(user, 'first_name', 'User'))}. Total warnings: {row['count']}")

async def warnings(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    with db() as con:
        row = con.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
                          (update.effective_chat.id, user.id)).fetchone()
    await reply(update, f"Warnings: {row['count'] if row else 0}")

async def resetwarns(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    with db() as con:
        con.execute("DELETE FROM warnings WHERE chat_id=? AND user_id=?",
                    (update.effective_chat.id, user.id))
        con.commit()
    await reply(update, "Warnings reset.")

# -------------------- ADMIN TOOLS --------------------

async def pin(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    if not update.effective_message.reply_to_message:
        return await reply(update, "Reply to a message to pin it.")
    try:
        await update.effective_message.reply_to_message.pin()
        await reply(update, "Message pinned.")
    except TelegramError as exc:
        await reply(update, f"Pin failed: {exc}")

async def unpin(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    try:
        await context.bot.unpin_chat_message(update.effective_chat.id)
        await reply(update, "Pinned message removed.")
    except TelegramError as exc:
        await reply(update, f"Unpin failed: {exc}")

async def promote(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.promote_chat_member(
            update.effective_chat.id, user.id,
            can_manage_chat=True, can_delete_messages=True,
            can_manage_video_chats=True, can_restrict_members=True,
            can_promote_members=False, can_change_info=True,
            can_invite_users=True, can_pin_messages=True,
            can_manage_topics=True
        )
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} promoted.")
    except TelegramError as exc:
        await reply(update, f"Promote failed: {exc}")

async def demote(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        await context.bot.promote_chat_member(
            update.effective_chat.id, user.id,
            can_manage_chat=False, can_delete_messages=False,
            can_manage_video_chats=False, can_restrict_members=False,
            can_promote_members=False, can_change_info=False,
            can_invite_users=False, can_pin_messages=False,
            can_manage_topics=False
        )
        await reply(update, f"{html.escape(getattr(user, 'first_name', 'User'))} demoted.")
    except TelegramError as exc:
        await reply(update, f"Demote failed: {exc}")

async def admins(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    try:
        members = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = ["👮 GROUP ADMINS"]
        for member in members:
            u = member.user
            lines.append(f"• {html.escape(u.first_name)}" + (f" (@{u.username})" if u.username else ""))
        await reply(update, "\n".join(lines), parse_mode=ParseMode.HTML)
    except TelegramError as exc:
        await reply(update, f"Couldn't get admins: {exc}")

async def get_id(update, context):
    chat = update.effective_chat
    msg = update.effective_message
    user = msg.reply_to_message.from_user if msg.reply_to_message else update.effective_user
    lines = [f"User ID: {user.id}"]
    if chat and chat.type in ("group", "supergroup"):
        lines.insert(0, f"Group ID: {chat.id}")
    await reply(update, "\n".join(lines))

# -------------------- GROUP SETTINGS --------------------

async def settings(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    cid = update.effective_chat.id
    lines = [
        "⚙️ GROUP SETTINGS",
        f"Auto schedule: {'Paused' if get_setting(cid, 'paused', 0) else 'Active'}",
        f"Messages: {'ON' if get_setting(cid, 'can_send_messages', 1) else 'OFF'}",
        f"Media: {'ON' if get_setting(cid, 'can_send_media', 1) else 'OFF'}",
        f"Polls: {'ON' if get_setting(cid, 'can_send_polls', 1) else 'OFF'}",
        f"Link previews: {'ON' if get_setting(cid, 'can_add_web_page_previews', 1) else 'OFF'}",
        f"Anti-link: {'ON' if get_setting(cid, 'antilink', 0) else 'OFF'}",
        f"Welcome: {'ON' if get_setting(cid, 'welcome', 1) else 'OFF'}",
    ]
    await reply(update, "\n".join(lines))

async def set_permission(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if len(context.args) != 2:
        return await reply(update, "Usage: /set messages|media|polls|links on|off")
    key_map = {
        "messages": "can_send_messages",
        "media": "can_send_media",
        "polls": "can_send_polls",
        "links": "can_add_web_page_previews"
    }
    key = key_map.get(context.args[0].lower())
    val = context.args[1].lower()
    if not key or val not in ("on", "off"):
        return await reply(update, "Usage: /set messages|media|polls|links on|off")
    set_setting(update.effective_chat.id, key, 1 if val == "on" else 0)
    await reply(update, f"{context.args[0].capitalize()} set to {val.upper()}.")

async def antilink(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Usage: /antilink on|off")
    enabled = context.args[0].lower() == "on"
    set_setting(update.effective_chat.id, "antilink", int(enabled))
    await reply(update, f"Anti-link {'enabled' if enabled else 'disabled'}.")

async def welcome_toggle(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Usage: /welcome on|off")
    enabled = context.args[0].lower() == "on"
    set_setting(update.effective_chat.id, "welcome", int(enabled))
    await reply(update, f"Welcome messages {'enabled' if enabled else 'disabled'}.")

async def setrules(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    text = update.effective_message.text.partition(" ")[2].strip()
    if not text:
        return await reply(update, "Usage: /setrules Your group rules")
    set_setting(update.effective_chat.id, "rules", text)
    await reply(update, "Group rules updated.")

async def rules(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    text = get_setting(update.effective_chat.id, "rules", "")
    await reply(update, text or "No group rules have been set.")

# -------------------- FILTERS & NOTES --------------------

def split_pair(raw):
    if "|" not in raw:
        return None, None
    left, right = raw.split("|", 1)
    return left.strip(), right.strip()

async def add_filter(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    keyword, response = split_pair(raw)
    if not keyword or not response:
        return await reply(update, "Usage: /filter keyword | response")
    with db() as con:
        con.execute("INSERT INTO filters(chat_id,keyword,response) VALUES(?,?,?) ON CONFLICT(chat_id,keyword) DO UPDATE SET response=excluded.response",
                    (update.effective_chat.id, keyword.lower(), response))
        con.commit()
    await reply(update, f"Filter added: {keyword}")

async def stop_filter(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    keyword = " ".join(context.args).strip().lower()
    if not keyword:
        return await reply(update, "Usage: /stopfilter keyword")
    with db() as con:
        cur = con.execute("DELETE FROM filters WHERE chat_id=? AND keyword=?",
                          (update.effective_chat.id, keyword))
        con.commit()
    await reply(update, "Filter removed." if cur.rowcount else "Filter not found.")

async def list_filters(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    with db() as con:
        rows = con.execute("SELECT keyword FROM filters WHERE chat_id=? ORDER BY keyword",
                           (update.effective_chat.id,)).fetchall()
    await reply(update, "Filters:\n" + "\n".join(f"• {r['keyword']}" for r in rows) if rows else "No filters saved.")

async def save_note(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    name, content = split_pair(raw)
    if not name or not content:
        return await reply(update, "Usage: /save name | note content")
    with db() as con:
        con.execute("INSERT INTO notes(chat_id,name,content) VALUES(?,?,?) ON CONFLICT(chat_id,name) DO UPDATE SET content=excluded.content",
                    (update.effective_chat.id, name.lower(), content))
        con.commit()
    await reply(update, f"Note '{name}' saved.")

async def get_note(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    name = " ".join(context.args).strip().lower()
    if not name:
        return await reply(update, "Usage: /get name")
    with db() as con:
        row = con.execute("SELECT content FROM notes WHERE chat_id=? AND name=?",
                          (update.effective_chat.id, name)).fetchone()
    await reply(update, row["content"] if row else "Note not found.")

async def list_notes(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    with db() as con:
        rows = con.execute("SELECT name FROM notes WHERE chat_id=? ORDER BY name",
                           (update.effective_chat.id,)).fetchall()
    await reply(update, "Saved notes:\n" + "\n".join(f"• {r['name']}" for r in rows) if rows else "No notes saved.")

# -------------------- AUTOMATIC GROUP MESSAGES --------------------

async def welcome_new_members(update, context):
    if not update.effective_chat or not is_group(update):
        return
    if not get_setting(update.effective_chat.id, "welcome", 1):
        return
    for member in update.effective_message.new_chat_members or []:
        if member.id == context.bot.id:
            continue
        first = html.escape(member.first_name or "there")
        await update.effective_message.reply_text(
            f"Welcome to the group, {first}.",
            parse_mode=ParseMode.HTML
        )

async def protect_links_and_filters(update, context):
    if not is_group(update):
        return
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or user.is_bot or not msg.text:
        return
    # Do not moderate group admins.
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user.id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return
    except TelegramError:
        pass

    if get_setting(update.effective_chat.id, "antilink", 0):
        if re.search(r"(https?://|www\.|t\.me/|telegram\.me/)", msg.text, re.I):
            try:
                await msg.delete()
            except TelegramError:
                pass
            return

    with db() as con:
        rows = con.execute("SELECT keyword,response FROM filters WHERE chat_id=?",
                           (update.effective_chat.id,)).fetchall()
    lowered = msg.text.lower()
    for row in rows:
        if row["keyword"] in lowered:
            await msg.reply_text(row["response"])
            break

# -------------------- COMMAND REGISTRATION --------------------

def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    command_map = {
        "start": start, "help": help_command,
        "addtime": addtime, "deltime": deltime, "schedule": schedule_list,
        "status": status, "pause": pause, "resume": resume,
        "lock": lock_group, "unlock": unlock_group,
        "purge": purge, "del": delete_message,
        "ban": ban, "unban": unban, "mute": mute, "unmute": unmute,
        "kick": kick, "warn": warn, "warnings": warnings, "resetwarns": resetwarns,
        "pin": pin, "unpin": unpin, "promote": promote, "demote": demote,
        "admins": admins, "id": get_id,
        "settings": settings, "set": set_permission, "antilink": antilink,
        "rules": rules, "setrules": setrules, "welcome": welcome_toggle,
        "filter": add_filter, "stopfilter": stop_filter, "filters": list_filters,
        "save": save_note, "get": get_note, "notes": list_notes,
    }
    for name, callback in command_map.items():
        app.add_handler(CommandHandler(name, callback, filters=filters.ChatType.GROUPS | filters.ChatType.PRIVATE))

    async def bang_dispatch(update, context):
        raw = (update.effective_message.text or "").strip()
        parts = raw[1:].split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        callback = command_map.get(command)
        if callback:
            context.args = parts[1:]
            await callback(update, context)

    app.add_handler(MessageHandler(filters.Regex(r"^![A-Za-z0-9_]+(?:@\w+)?(?:\s|$)"), bang_dispatch))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & ~filters.Regex(r"^!"), protect_links_and_filters))
    from telegram.ext import CallbackQueryHandler
    app.add_handler(CallbackQueryHandler(callbacks, pattern="^show_help$"))

    app.job_queue.run_repeating(
        scheduler, interval=CHECK_EVERY_SECONDS, first=2, name="auto-scheduler"
    )
    log.info("Group Management Bot starting. Timezone=%s interval=%ss", TIMEZONE, CHECK_EVERY_SECONDS)
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
