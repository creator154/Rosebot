import os
import re
import time
import html
import sqlite3
import logging
import asyncio
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatPermissions
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "bot_data.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
CHECK_EVERY_SECONDS = int(os.getenv("CHECK_EVERY_SECONDS", "15"))
BOT_USERNAME = os.getenv("BOT_USERNAME", "Group_help_robot").lstrip("@")
DEVELOPER_USERNAME = os.getenv("DEVELOPER_USERNAME", "HeySumit").lstrip("@")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

tz = ZoneInfo(TIMEZONE)
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("group-management-bot")

BIO_LINK_REGEX = re.compile(
    r"(?i)(?:https?://|www\.|(?:t|telegram)\.me/|telegram\.dog/|@[a-zA-Z0-9_]{4,})"
)
BIO_CACHE = {}
BIO_CACHE_TTL = 30

SETTING_MAP = {
    "messages": "can_send_messages",
    "photos": "can_send_photos",
    "videos": "can_send_videos",
    "stickers": "can_send_stickers",
    "audios": "can_send_audios",
    "documents": "can_send_documents",
    "polls": "can_send_polls",
    "links": "can_add_web_page_previews",
}

PERMISSION_COLUMNS = (
    "can_send_messages",
    "can_send_photos",
    "can_send_videos",
    "can_send_stickers",
    "can_send_audios",
    "can_send_documents",
    "can_send_polls",
    "can_add_web_page_previews",
)


class PG:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params)

    def commit(self):
        self.conn.commit()


@contextmanager
def db():
    if DATABASE_URL:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("Install psycopg[binary] for PostgreSQL.") from exc
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        try:
            with conn:
                yield PG(conn)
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
        statements = [
            "CREATE TABLE IF NOT EXISTS schedules (id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, start_time TEXT NOT NULL, end_time TEXT NOT NULL)",
            """CREATE TABLE IF NOT EXISTS group_settings (
                chat_id BIGINT PRIMARY KEY,
                paused INTEGER NOT NULL DEFAULT 0,
                can_send_messages INTEGER NOT NULL DEFAULT 0,
                can_send_photos INTEGER NOT NULL DEFAULT 0,
                can_send_videos INTEGER NOT NULL DEFAULT 0,
                can_send_stickers INTEGER NOT NULL DEFAULT 0,
                can_send_audios INTEGER NOT NULL DEFAULT 0,
                can_send_documents INTEGER NOT NULL DEFAULT 0,
                can_send_polls INTEGER NOT NULL DEFAULT 0,
                can_add_web_page_previews INTEGER NOT NULL DEFAULT 0,
                antilink INTEGER NOT NULL DEFAULT 0,
                welcome INTEGER NOT NULL DEFAULT 1,
                join_hider INTEGER NOT NULL DEFAULT 0,
                biolink INTEGER NOT NULL DEFAULT 0,
                rules TEXT NOT NULL DEFAULT ''
            )""",
            "CREATE TABLE IF NOT EXISTS warnings_v2 (chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id))",
            "CREATE TABLE IF NOT EXISTS filters (chat_id BIGINT NOT NULL, keyword TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(chat_id,keyword))",
            "CREATE TABLE IF NOT EXISTS notes (chat_id BIGINT NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY(chat_id,name))",
            "CREATE TABLE IF NOT EXISTS restricted_users (chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, notified INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,user_id))",
        ]
        with db() as con:
            for statement in statements:
                con.execute(statement)
            con.execute("ALTER TABLE restricted_users ADD COLUMN IF NOT EXISTS notified INTEGER NOT NULL DEFAULT 0")
            con.execute("ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS join_hider INTEGER NOT NULL DEFAULT 0")
            con.execute("ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS biolink INTEGER NOT NULL DEFAULT 0")
            for col in PERMISSION_COLUMNS:
                con.execute(f"ALTER TABLE group_settings ADD COLUMN IF NOT EXISTS {col} INTEGER NOT NULL DEFAULT 0")
                con.execute(f"ALTER TABLE group_settings ALTER COLUMN {col} SET DEFAULT 0")
    else:
        with db() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                start_time TEXT NOT NULL, end_time TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS group_settings (
                chat_id INTEGER PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0,
                can_send_messages INTEGER NOT NULL DEFAULT 0,
                can_send_photos INTEGER NOT NULL DEFAULT 0,
                can_send_videos INTEGER NOT NULL DEFAULT 0,
                can_send_stickers INTEGER NOT NULL DEFAULT 0,
                can_send_audios INTEGER NOT NULL DEFAULT 0,
                can_send_documents INTEGER NOT NULL DEFAULT 0,
                can_send_polls INTEGER NOT NULL DEFAULT 0,
                can_add_web_page_previews INTEGER NOT NULL DEFAULT 0,
                antilink INTEGER NOT NULL DEFAULT 0, welcome INTEGER NOT NULL DEFAULT 1,
                join_hider INTEGER NOT NULL DEFAULT 0, biolink INTEGER NOT NULL DEFAULT 0,
                rules TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS warnings_v2 (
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
            CREATE TABLE IF NOT EXISTS restricted_users (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat_id,user_id)
            );
            """)
            restricted_columns = [row[1] for row in con.execute("PRAGMA table_info(restricted_users)").fetchall()]
            if "notified" not in restricted_columns:
                con.execute("ALTER TABLE restricted_users ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
            columns = [row[1] for row in con.execute("PRAGMA table_info(group_settings)").fetchall()]
            if "join_hider" not in columns:
                con.execute("ALTER TABLE group_settings ADD COLUMN join_hider INTEGER NOT NULL DEFAULT 0")
            if "biolink" not in columns:
                con.execute("ALTER TABLE group_settings ADD COLUMN biolink INTEGER NOT NULL DEFAULT 0")
            for col in PERMISSION_COLUMNS:
                if col not in columns:
                    con.execute(f"ALTER TABLE group_settings ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")


def ensure_group(chat_id):
    with db() as con:
        con.execute(
            "INSERT INTO group_settings(chat_id) VALUES(?) ON CONFLICT(chat_id) DO NOTHING",
            (chat_id,)
        )


def get_setting(chat_id, key, default=None):
    allowed = {
        "paused", "can_send_messages", "can_send_photos", "can_send_videos",
        "can_send_stickers", "can_send_audios", "can_send_documents",
        "can_send_polls", "can_add_web_page_previews",
        "antilink", "welcome", "join_hider", "biolink", "rules"
    }
    if key not in allowed:
        raise ValueError("Invalid setting")
    ensure_group(chat_id)
    with db() as con:
        row = con.execute(
            f"SELECT {key} FROM group_settings WHERE chat_id=?", (chat_id,)
        ).fetchone()
    return row[key] if row else default


def set_setting(chat_id, key, value):
    allowed = {
        "paused", "can_send_messages", "can_send_photos", "can_send_videos",
        "can_send_stickers", "can_send_audios", "can_send_documents",
        "can_send_polls", "can_add_web_page_previews",
        "antilink", "welcome", "join_hider", "biolink", "rules"
    }
    if key not in allowed:
        raise ValueError("Invalid setting")
    ensure_group(chat_id)
    with db() as con:
        con.execute(
            f"UPDATE group_settings SET {key}=? WHERE chat_id=?",
            (value, chat_id)
        )


def is_group(update):
    chat = update.effective_chat
    return bool(chat and chat.type in ("group", "supergroup"))


async def reply(update, text, **kwargs):
    if update.effective_message:
        await update.effective_message.reply_text(text, **kwargs)


async def _auto_delete(message, delay=12):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except TelegramError:
        pass


async def is_admin(update, context, require_bot_admin=False):
    chat, user = update.effective_chat, update.effective_user
    msg = update.effective_message
    if not chat or not user:
        return False
    try:
        is_anon = (
            user.id == 1087968824
            or (msg and msg.sender_chat and msg.sender_chat.id == chat.id)
        )
        if not is_anon:
            member = await context.bot.get_chat_member(chat.id, user.id)
            if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                await reply(update, "Only group admins can use this command.")
                return False
        if require_bot_admin:
            bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
            if bot_member.status not in (
                ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER
            ):
                await reply(update, "Please make me an admin first.")
                return False
        return True
    except TelegramError:
        await reply(update, "I couldn't verify admin permissions.")
        return False


class TargetRef:
    def __init__(self, user_id, first_name=None, is_bot=False):
        self.id = user_id
        self.first_name = first_name or f"User {user_id}"
        self.is_bot = is_bot


async def target_user(update, context, allow_direct_id=False):
    msg = update.effective_message
    chat = update.effective_chat
    if msg and msg.reply_to_message:
        if msg.reply_to_message.left_chat_member:
            u = msg.reply_to_message.left_chat_member
            return TargetRef(u.id, u.first_name, u.is_bot)
        if msg.reply_to_message.from_user:
            u = msg.reply_to_message.from_user
            return TargetRef(u.id, u.first_name, u.is_bot)
    if context.args:
        raw_arg = context.args[0].strip()
        if raw_arg.isdigit():
            uid = int(raw_arg)
            try:
                member = await context.bot.get_chat_member(chat.id, uid)
                u = member.user
                return TargetRef(u.id, u.first_name, u.is_bot)
            except TelegramError:
                if allow_direct_id:
                    name = None
                    try:
                        chat_obj = await context.bot.get_chat(uid)
                        name = chat_obj.first_name or chat_obj.title
                    except TelegramError:
                        pass
                    return TargetRef(uid, name, False)
                await reply(update, "User nahi mila. User ID check karo.")
                return None
    await reply(
        update,
        "Kisi member ke message par Reply karke command bhejo.\n"
        "Ya numeric User ID use karo."
    )
    return None


def parse_clock(value):
    value = value.strip().upper().replace(" ", "")
    for fmt in ("%H:%M", "%I:%M%p", "%I%p"):
        try:
            return datetime.strptime(value, fmt).strftime("%H:%M")
        except ValueError:
            pass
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


def build_permissions(chat_id, opened, preserve_extras=None):
    extras = dict(preserve_extras or {})
    if not opened:
        return ChatPermissions(
            can_send_messages=False, can_send_audios=False,
            can_send_documents=False, can_send_photos=False,
            can_send_videos=False, can_send_video_notes=False,
            can_send_voice_notes=False, can_send_polls=False,
            can_send_other_messages=False, can_add_web_page_previews=False,
            api_kwargs=extras if extras else None
        )
    audios = bool(get_setting(chat_id, "can_send_audios", 0))
    videos = bool(get_setting(chat_id, "can_send_videos", 0))
    return ChatPermissions(
        can_send_messages=bool(get_setting(chat_id, "can_send_messages", 0)),
        can_send_audios=audios,
        can_send_documents=bool(get_setting(chat_id, "can_send_documents", 0)),
        can_send_photos=bool(get_setting(chat_id, "can_send_photos", 0)),
        can_send_videos=videos,
        can_send_video_notes=videos,
        can_send_voice_notes=audios,
        can_send_polls=bool(get_setting(chat_id, "can_send_polls", 0)),
        can_send_other_messages=bool(get_setting(chat_id, "can_send_stickers", 0)),
        can_add_web_page_previews=bool(
            get_setting(chat_id, "can_add_web_page_previews", 0)
        ),
        api_kwargs=extras if extras else None
    )


async def apply_group_state(context, chat_id, opened, announce=False):
    try:
        preserve_extras = {}
        try:
            chat_info = await context.bot.get_chat(chat_id)
            current_perms = getattr(chat_info, "permissions", None)
            if current_perms is not None:
                raw = current_perms.to_dict() if hasattr(current_perms, "to_dict") else {}
                for extra_key in ("can_send_reactions", "can_invite_users", "can_pin_messages", "can_change_info", "can_manage_topics"):
                    if extra_key in raw and raw[extra_key] is not None:
                        preserve_extras[extra_key] = raw[extra_key]
        except TelegramError:
            pass

        await context.bot.set_chat_permissions(
            chat_id=chat_id,
            permissions=build_permissions(chat_id, opened, preserve_extras=preserve_extras),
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
    states = context.application.bot_data.setdefault("schedule_states", {})
    for row in chats:
        chat_id = row["chat_id"]
        expected = scheduled_open(chat_id, now)
        if expected is None:
            continue
        previous = states.get(chat_id)
        if previous is None or previous != expected:
            await apply_group_state(context, chat_id, expected, announce=True)
            states[chat_id] = expected


HELP_TEXT = """🤖 GROUP MANAGEMENT BOT — HELP

⏰ AUTO SCHEDULE
/addtime 05:00 09:00 — Add daily open/lock timing
/deltime ID — Delete a schedule
/schedule — View schedules
/status — Check schedule status & active permissions
/pause — Pause auto schedule
/resume — Resume auto schedule

🔒 GROUP CONTROL
/lock — Lock the whole group
/unlock — Unlock the whole group
/lock url — Block member links
/unlock url — Allow member links
/purge — Delete replied message and newer messages
/del — Delete replied message

🛡️ MODERATION
/ban — Ban a member (reply or USER_ID, even if left)
/unban USER_ID — Unban by user ID
/mute — Mute a member (reply or USER_ID)
/unmute — Unmute a member (reply or USER_ID)
/kick — Remove a member
/warn — Give a warning (reply)
/warnings — View warnings (reply)
/resetwarns — Reset warnings (reply)

👮 ADMIN TOOLS
/promote — Promote a member
/demote — Remove admin rights
/admins — List group admins
/pin — Pin replied message
/unpin — Unpin message
/id — Show user and group IDs

⚙️ GROUP SETTINGS
/settings — View settings
/set messages|photos|videos|stickers|audios|documents|polls|links on|off
/rules — View rules
/setrules TEXT — Set rules
/welcome on|off
/joinhider on|off — Auto-delete join and leave notifications
/biolink on|off — Auto-block members with links in Telegram bio

📝 FILTERS & NOTES
/filter keyword | response
/stopfilter keyword
/filters
/save name | content
/get name
/notes

/start — Start bot
/help — Show this help
Commands also support ! prefix.
Make me an admin and grant required permissions.
"""


async def start(update, context):
    text = (
        "🤖 <b>GROUP MANAGEMENT BOT</b>\n\n"
        "One Bot. Complete Group Management.\n"
        "⏰ Smart Auto Schedule\n🛡️ Powerful Moderation\n"
        "👥 Multi-Group Management\n⚙️ Advanced Admin Tools\n\n"
        "Manage Everything. Automate Everything.\n\n"
        "Use /help to explore all commands and features."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "➕ Add Me to Your Group",
            url=f"https://t.me/{BOT_USERNAME}?startgroup=true"
        )],
        [
            InlineKeyboardButton("Developer", url=f"https://t.me/{DEVELOPER_USERNAME}"),
            InlineKeyboardButton("Information", callback_data="show_help")
        ]
    ])
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=keyboard
    )


async def help_command(update, context):
    await reply(update, HELP_TEXT)


async def callbacks(update, context):
    query = update.callback_query
    await query.answer()
    if query.data == "show_help":
        await query.message.reply_text(HELP_TEXT)


async def addtime(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    if not await is_admin(update, context, True):
        return
    if len(context.args) != 2:
        return await reply(update, "Usage: /addtime 05:00 09:00")
    try:
        start_t, end_t = map(parse_clock, context.args)
    except ValueError as exc:
        return await reply(update, str(exc))
    with db() as con:
        cur = con.execute(
            "INSERT INTO schedules(chat_id,start_time,end_time) VALUES(?,?,?) RETURNING id",
            (update.effective_chat.id, start_t, end_t)
        )
        sid = cur.fetchone()["id"]
    ensure_group(update.effective_chat.id)
    await reply(
        update,
        f"Schedule #{sid}: {display_clock(start_t)} – {display_clock(end_t)} added.\n"
        "Group will remain OPEN during this time."
    )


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
    await reply(update, "Schedule deleted." if cur.rowcount else "Schedule not found.")


async def schedule_list(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    rows = get_schedules(update.effective_chat.id)
    if not rows:
        return await reply(update, "No schedules added yet.")
    await reply(update, "⏰ GROUP SCHEDULES\n" + "\n".join(
        f"#{r['id']} — {display_clock(r['start_time'])} to {display_clock(r['end_time'])}"
        for r in rows
    ))


async def status(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in your group.")
    cid = update.effective_chat.id
    rows = get_schedules(cid)
    if not rows:
        return await reply(update, "No schedule configured.")
    paused = get_setting(cid, "paused", 0)
    opened = scheduled_open(cid, datetime.now(tz))
    state = "PAUSED" if paused else ("OPEN" if opened else "LOCKED")
    schedule_lines = "\n".join(
        f"• #{r['id']}: {display_clock(r['start_time'])} – {display_clock(r['end_time'])}"
        for r in rows
    )
    msg_on = bool(get_setting(cid, "can_send_messages", 0))
    photos_on = bool(get_setting(cid, "can_send_photos", 0))
    videos_on = bool(get_setting(cid, "can_send_videos", 0))
    stickers_on = bool(get_setting(cid, "can_send_stickers", 0))
    audios_on = bool(get_setting(cid, "can_send_audios", 0))
    docs_on = bool(get_setting(cid, "can_send_documents", 0))
    polls_on = bool(get_setting(cid, "can_send_polls", 0))
    links_on = bool(get_setting(cid, "can_add_web_page_previews", 0))
    antilink_on = bool(get_setting(cid, "antilink", 0))
    biolink_on = bool(get_setting(cid, "biolink", 0))

    text = (
        f"⏰ <b>SCHEDULE STATUS</b>\n\n"
        f"Current State: <b>{state}</b>\n"
        f"Timezone: {TIMEZONE}\n\n"
        f"<b>Timings:</b>\n{schedule_lines}\n\n"
        f"<b>When Schedule is OPEN:</b>\n"
        f"• Text Messages: {'✅ ON' if msg_on else '❌ OFF'}\n"
        f"• Photos: {'✅ ON' if photos_on else '❌ OFF'}\n"
        f"• Videos: {'✅ ON' if videos_on else '❌ OFF'}\n"
        f"• Stickers / GIFs: {'✅ ON' if stickers_on else '❌ OFF'}\n"
        f"• Audios / Voice: {'✅ ON' if audios_on else '❌ OFF'}\n"
        f"• Documents: {'✅ ON' if docs_on else '❌ OFF'}\n"
        f"• Polls: {'✅ ON' if polls_on else '❌ OFF'}\n"
        f"• Link Previews: {'✅ ON' if links_on else '❌ OFF'}\n\n"
        f"<b>Active Protections:</b>\n"
        f"• URL Blocker: {'🔒 ON' if antilink_on else '🔓 OFF'}\n"
        f"• Bio-Link Blocker: {'🔒 ON' if biolink_on else '🔓 OFF'}"
    )
    await reply(update, text, parse_mode=ParseMode.HTML)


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


async def lock_group(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    if context.args:
        if len(context.args) == 1 and context.args[0].lower() == "url":
            set_setting(update.effective_chat.id, "antilink", 1)
            return await reply(update, "🔒 URL links are now blocked.")
        return await reply(update, "Usage: /lock or /lock url")
    await apply_group_state(context, update.effective_chat.id, False)
    await reply(update, "Group locked.")


async def unlock_group(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    if context.args:
        if len(context.args) == 1 and context.args[0].lower() == "url":
            set_setting(update.effective_chat.id, "antilink", 0)
            return await reply(update, "🔓 URL links are now allowed.")
        return await reply(update, "Usage: /unlock or /unlock url")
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
    first, last = msg.reply_to_message.message_id, msg.message_id
    if last - first > 100:
        return await reply(update, "Purge is limited to 100 messages per command.")
    deleted = 0
    for mid in range(first, last + 1):
        try:
            await context.bot.delete_message(update.effective_chat.id, mid)
            deleted += 1
        except TelegramError:
            pass
    notice = await context.bot.send_message(
        update.effective_chat.id, f"Deleted {deleted} messages."
    )
    await asyncio.sleep(4)
    try:
        await notice.delete()
    except TelegramError:
        pass


async def ban(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context, allow_direct_id=True)
    if not user:
        return
    if user.id == context.bot.id:
        return await reply(update, "Main khud ko ban nahi kar sakta.")
    try:
        try:
            member = await context.bot.get_chat_member(update.effective_chat.id, user.id)
            if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                return await reply(update, "Group admins ko ban nahi kar sakte.")
        except TelegramError:
            pass
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await reply(update, f"🚫 {html.escape(user.first_name)} banned.")
    except TelegramError as exc:
        await reply(update, f"Ban failed (check User ID or 'Ban Users' permission): {exc}")


async def unban(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context, allow_direct_id=True)
    if not user:
        return
    try:
        await context.bot.unban_chat_member(
            update.effective_chat.id, user.id, only_if_banned=True
        )
        await reply(update, f"✅ {html.escape(user.first_name)} unbanned.")
    except TelegramError as exc:
        await reply(update, f"Unban failed: {exc}")


async def mute(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context, allow_direct_id=True)
    if not user:
        return
    if user.id == context.bot.id:
        return await reply(update, "Main khud ko mute nahi kar sakta.")
    try:
        try:
            member = await context.bot.get_chat_member(update.effective_chat.id, user.id)
            if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                return await reply(update, "Group admins ko mute nahi kar sakte.")
        except TelegramError:
            pass
        await context.bot.restrict_chat_member(
            update.effective_chat.id, user.id,
            ChatPermissions(
                can_send_messages=False, can_send_audios=False,
                can_send_documents=False, can_send_photos=False,
                can_send_videos=False, can_send_video_notes=False,
                can_send_voice_notes=False, can_send_polls=False,
                can_send_other_messages=False
            )
        )
        await reply(update, f"🔇 {html.escape(user.first_name)} muted.")
    except TelegramError as exc:
        await reply(update, f"Mute failed: {exc}")


async def unmute(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context, allow_direct_id=True)
    if not user:
        return
    try:
        await context.bot.restrict_chat_member(
            update.effective_chat.id, user.id,
            ChatPermissions(
                can_send_messages=True, can_send_audios=True,
                can_send_documents=True, can_send_photos=True,
                can_send_videos=True, can_send_video_notes=True,
                can_send_voice_notes=True, can_send_polls=True,
                can_send_other_messages=True, can_add_web_page_previews=True
            )
        )
        await reply(update, f"🔊 {html.escape(user.first_name)} unmuted.")
    except TelegramError as exc:
        await reply(update, f"Unmute failed: {exc}")


async def kick(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    user = await target_user(update, context)
    if not user:
        return
    if user.id == context.bot.id:
        return await reply(update, "Main khud ko remove nahi kar sakta.")
    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user.id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return await reply(update, "Group admins ko remove nahi kar sakte.")
        await context.bot.ban_chat_member(update.effective_chat.id, user.id)
        await context.bot.unban_chat_member(update.effective_chat.id, user.id)
        await reply(update, f"{html.escape(user.first_name)} removed.")
    except TelegramError as exc:
        await reply(update, f"Kick failed: {exc}")


async def warn(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    if user.is_bot:
        return await reply(update, "Bots ko warning nahi de sakte.")

    try:
        member = await context.bot.get_chat_member(update.effective_chat.id, user.id)
        if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return await reply(update, "Admins ko warning nahi de sakte.")

        with db() as con:
            con.execute(
                """INSERT INTO warnings_v2 (chat_id, user_id, count)
                   VALUES (?, ?, 1)
                   ON CONFLICT(chat_id, user_id)
                   DO UPDATE SET count = warnings_v2.count + 1""",
                (update.effective_chat.id, user.id)
            )
            row = con.execute(
                "SELECT count FROM warnings_v2 WHERE chat_id=? AND user_id=?",
                (update.effective_chat.id, user.id)
            ).fetchone()

        if not row:
            raise RuntimeError("Warning row was not created.")

        count = int(row["count"])

        if count >= 3:
            try:
                await context.bot.ban_chat_member(
                    chat_id=update.effective_chat.id,
                    user_id=user.id
                )
                await reply(
                    update,
                    f"🚫 {html.escape(user.first_name)} received the 3rd warning "
                    "and has been permanently banned."
                )
            except TelegramError as exc:
                log.exception("Automatic permanent ban failed")
                await reply(
                    update,
                    f"⚠️ Warning {count}/3 saved, but automatic ban failed. "
                    f"Please check that the bot is an admin with ban-user permission. ({html.escape(str(exc))})"
                )
        else:
            await reply(
                update,
                f"⚠️ Warning issued to {html.escape(user.first_name)}.\n"
                f"Total warnings: {count}/3"
            )
    except Exception:
        log.exception("Warning command failed")
        await reply(update, "Warning save nahi ho payi. Logs check karo.")


async def warnings(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        with db() as con:
            row = con.execute(
                "SELECT count FROM warnings_v2 WHERE chat_id=? AND user_id=?",
                (update.effective_chat.id, user.id)
            ).fetchone()
        count = row["count"] if row else 0
        await reply(update, f"⚠️ {html.escape(user.first_name)} has {count} warning(s).")
    except Exception:
        log.exception("Warnings lookup failed")
        await reply(update, "Warnings load nahi ho payi. Logs check karo.")


async def resetwarns(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    user = await target_user(update, context)
    if not user:
        return
    try:
        with db() as con:
            con.execute(
                "DELETE FROM warnings_v2 WHERE chat_id=? AND user_id=?",
                (update.effective_chat.id, user.id)
            )
        await reply(update, f"Warnings reset for {html.escape(user.first_name)}.")
    except Exception:
        log.exception("Warning reset failed")
        await reply(update, "Warnings reset nahi ho payi. Logs check karo.")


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
        await reply(update, f"{html.escape(user.first_name)} promoted.")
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
        await reply(update, f"{html.escape(user.first_name)} demoted.")
    except TelegramError as exc:
        await reply(update, f"Demote failed: {exc}")


async def admins(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    try:
        members = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = ["👮 GROUP ADMINS"]
        for item in members:
            u = item.user
            lines.append(
                f"• {html.escape(u.first_name)}" +
                (f" (@{html.escape(u.username)})" if u.username else "")
            )
        await reply(update, "\n".join(lines), parse_mode=ParseMode.HTML)
    except TelegramError as exc:
        await reply(update, f"Couldn't get admins: {exc}")


async def get_id(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if msg.reply_to_message:
        user = msg.reply_to_message.left_chat_member or msg.reply_to_message.from_user
    else:
        user = update.effective_user
    lines = [f"User ID: {user.id}"]
    if chat and chat.type in ("group", "supergroup"):
        lines.insert(0, f"Group ID: {chat.id}")
    await reply(update, "\n".join(lines))


async def settings(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    cid = update.effective_chat.id
    lines = [
        "⚙️ GROUP SETTINGS",
        f"Auto schedule: {'Paused' if get_setting(cid, 'paused', 0) else 'Active'}",
        f"Messages: {'ON' if get_setting(cid, 'can_send_messages', 0) else 'OFF'}",
        f"Photos: {'ON' if get_setting(cid, 'can_send_photos', 0) else 'OFF'}",
        f"Videos: {'ON' if get_setting(cid, 'can_send_videos', 0) else 'OFF'}",
        f"Stickers / GIFs: {'ON' if get_setting(cid, 'can_send_stickers', 0) else 'OFF'}",
        f"Audios / Voice: {'ON' if get_setting(cid, 'can_send_audios', 0) else 'OFF'}",
        f"Documents: {'ON' if get_setting(cid, 'can_send_documents', 0) else 'OFF'}",
        f"Polls: {'ON' if get_setting(cid, 'can_send_polls', 0) else 'OFF'}",
        f"Link previews: {'ON' if get_setting(cid, 'can_add_web_page_previews', 0) else 'OFF'}",
        f"URL lock: {'ON' if get_setting(cid, 'antilink', 0) else 'OFF'}",
        f"Welcome: {'ON' if get_setting(cid, 'welcome', 1) else 'OFF'}",
        f"Join hider: {'ON' if get_setting(cid, 'join_hider', 0) else 'OFF'}",
        f"Bio-link restriction: {'ON' if get_setting(cid, 'biolink', 0) else 'OFF'}"
    ]
    await reply(update, "\n".join(lines))


async def set_permission(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if len(context.args) != 2:
        return await reply(
            update,
            "Usage: /set messages|photos|videos|stickers|audios|documents|polls|links on|off"
        )
    item = context.args[0].lower()
    val = context.args[1].lower()
    key = SETTING_MAP.get(item)
    if not key or val not in ("on", "off"):
        return await reply(
            update,
            "Usage: /set messages|photos|videos|stickers|audios|documents|polls|links on|off"
        )
    cid = update.effective_chat.id
    state = int(val == "on")
    set_setting(cid, key, state)

    if scheduled_open(cid, datetime.now(tz)):
        await apply_group_state(context, cid, True, announce=False)

    await reply(update, f"✅ {item.capitalize()} permanently set to {val.upper()} (for open schedule).")


async def antilink(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Use /lock url to block links or /unlock url to allow them.")
    enabled = context.args[0].lower() == "on"
    set_setting(update.effective_chat.id, "antilink", int(enabled))
    await reply(update, f"URL links {'blocked' if enabled else 'allowed'}.")


async def welcome_toggle(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Usage: /welcome on|off")
    enabled = context.args[0].lower() == "on"
    set_setting(update.effective_chat.id, "welcome", int(enabled))
    await reply(update, f"Welcome messages {'enabled' if enabled else 'disabled'}.")


async def join_hider_toggle(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Usage: /joinhider on|off")
    enabled = context.args[0].lower() == "on"
    set_setting(update.effective_chat.id, "join_hider", int(enabled))
    await reply(update, f"Join hider {'enabled' if enabled else 'disabled'}.")


async def biolink_command(update, context):
    if not is_group(update) or not await is_admin(update, context, True):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        return await reply(update, "Usage: /biolink on|off")

    action = context.args[0].lower()
    set_setting(update.effective_chat.id, "biolink", int(action == "on"))

    if action == "on":
        await reply(
            update,
            "🔒 Auto Bio-Link restriction is now ON.\n"
            "Members with links in their Telegram bio will have their messages automatically deleted."
        )
    else:
        await reply(update, "🔓 Auto Bio-Link restriction is now OFF.")


def build_biolink_notice_text(group):
    group_name = html.escape(group.title or "this group")
    return (
        "⚠️ <b>Group Message Restricted</b>\n\n"
        f"You cannot send messages in <b>{group_name}</b> because your Telegram bio contains a link.\n\n"
        "Please remove the link from your bio. Once it's removed and verified by an admin, "
        "your messaging restriction can be lifted.\n\n"
        "Thank you for your cooperation.\n"
        "— Group Management Bot"
    )


async def send_biolink_notice(context, group, user):
    text = build_biolink_notice_text(group)
    try:
        await context.bot.send_message(chat_id=user.id, text=text, parse_mode=ParseMode.HTML)
        return True
    except TelegramError as exc:
        log.info("Could not DM restricted user %s: %s", user.id, exc)
        return False


async def check_user_biolink(context, user_id):
    now = time.time()
    cached = BIO_CACHE.get(user_id)
    if cached and (now - cached[1]) < BIO_CACHE_TTL:
        return cached[0]

    try:
        chat_info = await context.bot.get_chat(user_id)
        bio = chat_info.bio or ""
        has_link = bool(BIO_LINK_REGEX.search(bio))
        BIO_CACHE[user_id] = (has_link, now)
        return has_link
    except TelegramError as exc:
        log.debug("Could not fetch bio for user %s: %s", user_id, exc)
        return False


async def handle_biolink_violation(update, context, msg, user):
    try:
        await msg.delete()
    except TelegramError as exc:
        log.warning("Could not delete bio-link message: %s", exc)

    with db() as con:
        row = con.execute(
            "SELECT notified FROM restricted_users WHERE chat_id=? AND user_id=?",
            (update.effective_chat.id, user.id)
        ).fetchone()
        already_notified = bool(row and row["notified"] == 1)

        if not already_notified:
            dm_ok = await send_biolink_notice(context, update.effective_chat, user)
            if not dm_ok:
                mention = f'<a href="tg://user?id={user.id}">{html.escape(user.first_name)}</a>'
                group_alert = (
                    f"{mention}\n\n" + build_biolink_notice_text(update.effective_chat)
                )
                try:
                    warn_msg = await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text=group_alert,
                        parse_mode=ParseMode.HTML
                    )
                    asyncio.create_task(_auto_delete(warn_msg, 12))
                except TelegramError:
                    pass

            con.execute(
                "INSERT INTO restricted_users(chat_id,user_id,notified) VALUES(?,?,1) "
                "ON CONFLICT(chat_id,user_id) DO UPDATE SET notified=1",
                (update.effective_chat.id, user.id)
            )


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
    await reply(update, get_setting(update.effective_chat.id, "rules", "") or "No group rules have been set.")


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
        con.execute(
            "INSERT INTO filters(chat_id,keyword,response) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,keyword) DO UPDATE SET response=excluded.response",
            (update.effective_chat.id, keyword.lower(), response)
        )
    await reply(update, f"Filter added: {keyword}")


async def stop_filter(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    keyword = " ".join(context.args).strip().lower()
    if not keyword:
        return await reply(update, "Usage: /stopfilter keyword")
    with db() as con:
        cur = con.execute(
            "DELETE FROM filters WHERE chat_id=? AND keyword=?",
            (update.effective_chat.id, keyword)
        )
    await reply(update, "Filter removed." if cur.rowcount else "Filter not found.")


async def list_filters(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    with db() as con:
        rows = con.execute(
            "SELECT keyword FROM filters WHERE chat_id=? ORDER BY keyword",
            (update.effective_chat.id,)
        ).fetchall()
    await reply(update, "Filters:\n" + "\n".join(f"• {r['keyword']}" for r in rows) if rows else "No filters saved.")


async def save_note(update, context):
    if not is_group(update) or not await is_admin(update, context):
        return
    raw = update.effective_message.text.partition(" ")[2].strip()
    name, content = split_pair(raw)
    if not name or not content:
        return await reply(update, "Usage: /save name | note content")
    with db() as con:
        con.execute(
            "INSERT INTO notes(chat_id,name,content) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,name) DO UPDATE SET content=excluded.content",
            (update.effective_chat.id, name.lower(), content)
        )
    await reply(update, f"Note '{name}' saved.")


async def get_note(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    name = " ".join(context.args).strip().lower()
    if not name:
        return await reply(update, "Usage: /get name")
    with db() as con:
        row = con.execute(
            "SELECT content FROM notes WHERE chat_id=? AND name=?",
            (update.effective_chat.id, name)
        ).fetchone()
    await reply(update, row["content"] if row else "Note not found.")


async def list_notes(update, context):
    if not is_group(update):
        return await reply(update, "Use this command in a group.")
    with db() as con:
        rows = con.execute(
            "SELECT name FROM notes WHERE chat_id=? ORDER BY name",
            (update.effective_chat.id,)
        ).fetchall()
    await reply(update, "Saved notes:\n" + "\n".join(f"• {r['name']}" for r in rows) if rows else "No notes saved.")


async def welcome_new_members(update, context):
    if not update.effective_chat or not is_group(update):
        return
    msg = update.effective_message
    if not msg:
        return

    new_members = list(msg.new_chat_members or [])

    if get_setting(update.effective_chat.id, "join_hider", 0):
        try:
            await msg.delete()
        except TelegramError as exc:
            log.warning("Could not delete join/leave service message: %s", exc)

    if not get_setting(update.effective_chat.id, "welcome", 1):
        return
    for member in new_members:
        if member.id != context.bot.id:
            first = html.escape(member.first_name or "there")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"Welcome to the group, {first}.",
                parse_mode=ParseMode.HTML,
            )


async def protect_links_and_filters(update, context):
    if not is_group(update):
        return

    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or user.is_bot:
        return

    try:
        member = await context.bot.get_chat_member(
            update.effective_chat.id, user.id
        )
        if member.status in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        ):
            return
    except TelegramError as exc:
        log.warning("Could not check sender status for %s: %s", user.id, exc)

    if get_setting(update.effective_chat.id, "biolink", 0):
        has_bio_link = await check_user_biolink(context, user.id)
        if has_bio_link:
            await handle_biolink_violation(update, context, msg, user)
            return
        else:
            with db() as con:
                con.execute(
                    "DELETE FROM restricted_users WHERE chat_id=? AND user_id=?",
                    (update.effective_chat.id, user.id)
                )

    content = msg.text or msg.caption or ""
    if not content:
        return

    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    entity_types = {
        str(getattr(entity, "type", "")).lower()
        for entity in entities
    }
    has_link_entity = any(
        item.endswith("url") or item.endswith("text_link")
        for item in entity_types
    )

    url_pattern = re.compile(
        r"""(?ix)
        (?:
            https?://
            |
            www\.
            |
            (?:t|telegram)\.me/
            |
            telegram\.dog/
        )
        """
    )
    contains_url = bool(url_pattern.search(content)) or has_link_entity

    if get_setting(update.effective_chat.id, "antilink", 0) and contains_url:
        try:
            await msg.delete()
            log.info(
                "Deleted URL message chat=%s user=%s message=%s",
                update.effective_chat.id, user.id, msg.message_id
            )
        except TelegramError as exc:
            log.warning(
                "Could not delete URL message chat=%s user=%s message=%s: %s",
                update.effective_chat.id, user.id, msg.message_id, exc
            )
        return

    if not msg.text:
        return

    with db() as con:
        rows = con.execute(
            "SELECT keyword,response FROM filters WHERE chat_id=?",
            (update.effective_chat.id,)
        ).fetchall()

    lowered = msg.text.lower()
    for row in rows:
        if row["keyword"] in lowered:
            await msg.reply_text(row["response"])
            break


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    command_map = {
        "start": start, "help": help_command,
        "addtime": addtime, "deltime": deltime, "schedule": schedule_list,
        "status": status, "pause": pause, "resume": resume,
        "lock": lock_group, "unlock": unlock_group, "purge": purge, "del": delete_message,
        "ban": ban, "unban": unban, "mute": mute, "unmute": unmute,
        "kick": kick, "warn": warn, "warnings": warnings, "resetwarns": resetwarns,
        "pin": pin, "unpin": unpin, "promote": promote, "demote": demote,
        "admins": admins, "id": get_id,
        "settings": settings, "set": set_permission,
        "rules": rules, "setrules": setrules, "welcome": welcome_toggle,
        "joinhider": join_hider_toggle, "biolink": biolink_command,
        "filter": add_filter, "stopfilter": stop_filter, "filters": list_filters,
        "save": save_note, "get": get_note, "notes": list_notes
    }
    for name, callback in command_map.items():
        app.add_handler(CommandHandler(
            name, callback,
            filters=filters.ChatType.GROUPS | filters.ChatType.PRIVATE
        ))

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

    app.add_handler(MessageHandler(
        filters.Regex(r"^![A-Za-z0-9_]+(?:@\w+)?(?:\s|$)"), bang_dispatch
    ))
    app.add_handler(MessageHandler(
        (filters.StatusUpdate.NEW_CHAT_MEMBERS | filters.StatusUpdate.LEFT_CHAT_MEMBER), welcome_new_members
    ))
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS
        & ~filters.COMMAND
        & ~filters.Regex(r"^!")
        & ~filters.StatusUpdate.ALL,
        protect_links_and_filters
    ))
    app.add_handler(CallbackQueryHandler(callbacks, pattern="^show_help$"))
    if app.job_queue is None:
        raise RuntimeError(
            'JobQueue missing. Install "python-telegram-bot[job-queue]".'
        )
    app.job_queue.run_repeating(
        scheduler, interval=CHECK_EVERY_SECONDS, first=2, name="auto-scheduler"
    )
    log.info(
        "Group Management Bot starting. Timezone=%s interval=%ss",
        TIMEZONE, CHECK_EVERY_SECONDS
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
