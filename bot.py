import logging
import os
import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Update, ChatPermissions
from telegram.constants import ChatMemberStatus, ChatType
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "bot_data.db")
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
CHECK_EVERY_SECONDS = max(5, int(os.getenv("CHECK_EVERY_SECONDS", "15")))
SYNC_REFRESH_SECONDS = 300
WARN_LIMIT = 3
PURGE_LIMIT = 100

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("group-management-bot")

PERMISSION_FIELDS = {
    "text": "can_send_messages", "photos": "can_send_photos",
    "videos": "can_send_videos", "documents": "can_send_documents",
    "audio": "can_send_audios", "voice": "can_send_voice_notes",
    "videonotes": "can_send_video_notes", "stickers": "can_send_other_messages",
    "polls": "can_send_polls", "linkpreview": "can_add_web_page_previews",
}
DEFAULTS = {field: True for field in PERMISSION_FIELDS.values()}
last_state = {}
last_applied_at = {}


def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            start_time TEXT NOT NULL, end_time TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS group_settings (
            chat_id INTEGER PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0,
            can_send_messages INTEGER NOT NULL DEFAULT 1,
            can_send_photos INTEGER NOT NULL DEFAULT 1,
            can_send_videos INTEGER NOT NULL DEFAULT 1,
            can_send_documents INTEGER NOT NULL DEFAULT 1,
            can_send_audios INTEGER NOT NULL DEFAULT 1,
            can_send_voice_notes INTEGER NOT NULL DEFAULT 1,
            can_send_video_notes INTEGER NOT NULL DEFAULT 1,
            can_send_other_messages INTEGER NOT NULL DEFAULT 1,
            can_send_polls INTEGER NOT NULL DEFAULT 1,
            can_add_web_page_previews INTEGER NOT NULL DEFAULT 1)""")
        con.execute("""CREATE TABLE IF NOT EXISTS moderation_settings (
            chat_id INTEGER PRIMARY KEY, antilink INTEGER NOT NULL DEFAULT 0,
            welcome INTEGER NOT NULL DEFAULT 1, rules TEXT NOT NULL DEFAULT '')""")
        con.execute("""CREATE TABLE IF NOT EXISTS warnings (
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id,user_id))""")
        con.execute("""CREATE TABLE IF NOT EXISTS filters (
            chat_id INTEGER NOT NULL, keyword TEXT NOT NULL, response TEXT NOT NULL,
            PRIMARY KEY(chat_id,keyword))""")
        con.execute("""CREATE TABLE IF NOT EXISTS notes (
            chat_id INTEGER NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL,
            PRIMARY KEY(chat_id,name))""")


def ensure_group(chat_id):
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO group_settings(chat_id) VALUES (?)", (chat_id,))
        con.execute("INSERT OR IGNORE INTO moderation_settings(chat_id) VALUES (?)", (chat_id,))


def get_group_settings(chat_id):
    ensure_group(chat_id)
    with connect() as con:
        return con.execute("SELECT * FROM group_settings WHERE chat_id=?", (chat_id,)).fetchone()


def get_mod_settings(chat_id):
    ensure_group(chat_id)
    with connect() as con:
        return con.execute("SELECT * FROM moderation_settings WHERE chat_id=?", (chat_id,)).fetchone()


def set_group_value(chat_id, column, value):
    if column not in DEFAULTS and column != "paused":
        raise ValueError("Invalid setting")
    ensure_group(chat_id)
    with connect() as con:
        con.execute(f"UPDATE group_settings SET {column}=? WHERE chat_id=?", (int(value), chat_id))


def get_schedules(chat_id):
    with connect() as con:
        return con.execute("SELECT id,start_time,end_time FROM schedules WHERE chat_id=? ORDER BY start_time,id", (chat_id,)).fetchall()


def parse_time(value):
    raw = value.strip().upper().replace(" ", "")
    for fmt in ("%H:%M", "%I:%M%p"):
        try:
            return datetime.strptime(raw, fmt).strftime("%H:%M")
        except ValueError:
            pass
    raise ValueError("Time format galat hai. Example: 06:45AM, 06:45 PM ya 18:45.")


def display_time(value):
    return datetime.strptime(value, "%H:%M").strftime("%I:%M %p")


def minute(value):
    h, m = map(int, value.split(":"))
    return h * 60 + m


def covered_minutes(start, end):
    a, b = minute(start), minute(end)
    if a == b:
        raise ValueError("Start aur end time same nahi ho sakte.")
    out, cur = set(), a
    while cur != b:
        out.add(cur)
        cur = (cur + 1) % 1440
    return out


def is_open_now(rows):
    if not rows:
        return None
    now = datetime.now(TIMEZONE)
    current = now.hour * 60 + now.minute
    for row in rows:
        start, end = minute(row["start_time"]), minute(row["end_time"])
        if start < end and start <= current < end:
            return True
        if start > end and (current >= start or current < end):
            return True
    return False


async def admin_only(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user = update.effective_chat, update.effective_user
    if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await update.effective_message.reply_text("Is command ko group mein use karein.")
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            await update.effective_message.reply_text("Sirf group admins ye command use kar sakte hain.")
            return False
        return True
    except Exception:
        log.exception("Admin check failed")
        await update.effective_message.reply_text("Admin verify nahi ho paya.")
        return False


async def check_bot_admin(chat_id, context, permission="can_restrict_members"):
    member = await context.bot.get_chat_member(chat_id, context.bot.id)
    if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        raise RuntimeError("Bot ko group admin banayein.")
    if member.status == ChatMemberStatus.ADMINISTRATOR and permission and not getattr(member, permission, False):
        raise RuntimeError(f"Bot ko {permission.replace('can_', '').replace('_', ' ')} permission dein.")


def permission_object(settings, locked=False):
    return ChatPermissions(**{field: (False if locked else bool(settings[field])) for field in DEFAULTS})


async def apply_group_state(chat_id, opened, context):
    settings = get_group_settings(chat_id)
    await check_bot_admin(chat_id, context)
    await context.bot.set_chat_permissions(
        chat_id=chat_id, permissions=permission_object(settings, locked=not opened),
        use_independent_chat_permissions=True,
    )


async def sync_one(chat_id, context, force=False):
    settings = get_group_settings(chat_id)
    if settings["paused"]:
        return
    now = datetime.now(TIMEZONE)
    state = is_open_now(get_schedules(chat_id))
    if state is None:
        return
    previous = last_state.get(chat_id)
    last_sync = last_applied_at.get(chat_id)
    elapsed = (now - last_sync).total_seconds() if last_sync else SYNC_REFRESH_SECONDS + 1
    if not (force or previous != state or elapsed >= SYNC_REFRESH_SECONDS):
        return
    await apply_group_state(chat_id, state, context)
    last_state[chat_id] = state
    last_applied_at[chat_id] = now
    log.info("Group %s synchronized: %s", chat_id, "OPEN" if state else "LOCKED")
    if previous is False and state is True:
        await context.bot.send_message(chat_id, "🟢 Group Open Now!")
    elif previous is True and state is False:
        await context.bot.send_message(chat_id, "🔒 Group Locked Now!")


async def scheduler(context: ContextTypes.DEFAULT_TYPE):
    log.info("Scheduler | India time: %s", datetime.now(TIMEZONE).strftime("%d-%m-%Y %I:%M:%S %p"))
    with connect() as con:
        chats = con.execute("SELECT chat_id FROM group_settings").fetchall()
    for row in chats:
        try:
            await sync_one(row["chat_id"], context)
        except Exception:
            log.exception("Scheduler failed for group %s", row["chat_id"])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🤖 Group Management Bot\n\n"
        "SCHEDULE: /addtime /deltime /schedule /status /pause /resume\n"
        "LOCK: /lock /unlock\n"
        "MODERATION: /purge /del /ban /unban /mute /unmute /kick /warn /warnings /resetwarns\n"
        "ADMIN: /pin /unpin /promote /demote /admins\n"
        "TOOLS: /rules /setrules /welcome /antilink /filter /stopfilter /filters /save /get /notes\n\n"
        "Commands / and ! dono se chal sakte hain.\n"
        f"Timezone: {TIMEZONE}"
    )


async def addtime(update, context):
    if not await admin_only(update, context): return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Use: /addtime 05:00AM 08:00AM")
        return
    try:
        chat_id = update.effective_chat.id
        start, end = parse_time(context.args[0]), parse_time(context.args[1])
        new_set = covered_minutes(start, end)
        for old in get_schedules(chat_id):
            if new_set & covered_minutes(old["start_time"], old["end_time"]):
                await update.effective_message.reply_text(f"Ye time schedule #{old['id']} se overlap karta hai.")
                return
        with connect() as con:
            cur = con.execute("INSERT INTO schedules(chat_id,start_time,end_time) VALUES(?,?,?)", (chat_id,start,end))
            sid = cur.lastrowid
        last_state.pop(chat_id, None); last_applied_at.pop(chat_id, None)
        await update.effective_message.reply_text(f"✅ Schedule #{sid} added: {display_time(start)} – {display_time(end)}\nGroup is time ke beech OPEN rahega; baaki waqt LOCK.")
        await sync_one(chat_id, context, force=True)
    except Exception as exc:
        await update.effective_message.reply_text(f"❌ {exc}")


async def deltime(update, context):
    if not await admin_only(update, context): return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Use: /deltime 1"); return
    chat_id, sid = update.effective_chat.id, int(context.args[0])
    with connect() as con:
        cur = con.execute("DELETE FROM schedules WHERE id=? AND chat_id=?", (sid,chat_id))
    if not cur.rowcount:
        await update.effective_message.reply_text("Schedule ID nahi mila."); return
    last_state.pop(chat_id, None); last_applied_at.pop(chat_id, None)
    await update.effective_message.reply_text(f"🗑 Schedule #{sid} deleted.")
    await sync_one(chat_id, context, force=True)


async def schedule_cmd(update, context):
    if not await admin_only(update, context): return
    rows = get_schedules(update.effective_chat.id)
    if not rows:
        await update.effective_message.reply_text("Koi schedule nahi. /addtime 05:00AM 08:00AM"); return
    lines = [f"#{r['id']} {display_time(r['start_time'])} – {display_time(r['end_time'])} (OPEN)" for r in rows]
    await update.effective_message.reply_text("📅 Daily schedule:\n" + "\n".join(lines) + f"\nTimezone: {TIMEZONE}")


async def status_cmd(update, context):
    if not await admin_only(update, context): return
    chat_id = update.effective_chat.id
    settings, rows = get_group_settings(chat_id), get_schedules(chat_id)
    state = is_open_now(rows)
    label = "⏸ PAUSED" if settings["paused"] else ("⚪ NO SCHEDULE" if state is None else ("🟢 OPEN" if state else "🔒 LOCKED"))
    await update.effective_message.reply_text(f"Status: {label}\nSchedules: {len(rows)}\nTime: {datetime.now(TIMEZONE).strftime('%I:%M:%S %p')}")


async def settings_cmd(update, context):
    if not await admin_only(update, context): return
    s = get_group_settings(update.effective_chat.id)
    await update.effective_message.reply_text("\n".join(["⚙️ Group permissions:"] + [f"{'ON' if s[v] else 'OFF'} — {k}" for k,v in [("Text","can_send_messages"),("Photos","can_send_photos"),("Videos","can_send_videos"),("Documents","can_send_documents"),("Audio","can_send_audios"),("Voice","can_send_voice_notes"),("Video notes","can_send_video_notes"),("Stickers","can_send_other_messages"),("Polls","can_send_polls"),("Link previews","can_add_web_page_previews")]] + ["Change: /set photos off", "All media: /set media off"]))


async def set_cmd(update, context):
    if not await admin_only(update, context): return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Use: /set photos off | Options: text/photos/videos/documents/audio/voice/videonotes/stickers/polls/linkpreview/media"); return
    key, raw = context.args[0].lower(), context.args[1].lower()
    if raw not in ("on","off"):
        await update.effective_message.reply_text("Value on ya off honi chahiye."); return
    mapping = {"media":["can_send_photos","can_send_videos","can_send_documents","can_send_audios","can_send_voice_notes","can_send_video_notes"],"stickers":["can_send_other_messages"],"sticker":["can_send_other_messages"],"gif":["can_send_other_messages"],"gifs":["can_send_other_messages"],"linkpreview":["can_add_web_page_previews"],"links":["can_add_web_page_previews"],"videonotes":["can_send_video_notes"]}
    cols = mapping.get(key, [PERMISSION_FIELDS[key]] if key in PERMISSION_FIELDS else None)
    if not cols:
        await update.effective_message.reply_text("Unknown setting. /settings dekhein."); return
    for col in cols: set_group_value(update.effective_chat.id, col, raw == "on")
    await update.effective_message.reply_text(f"✅ {key} {raw.upper()} set.")


async def lock_cmd(update, context):
    if not await admin_only(update, context): return
    try:
        await apply_group_state(update.effective_chat.id, False, context)
        last_state[update.effective_chat.id] = False
        last_applied_at[update.effective_chat.id] = datetime.now(TIMEZONE)
        await update.effective_message.reply_text("🔒 Group locked.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def unlock_cmd(update, context):
    if not await admin_only(update, context): return
    try:
        await apply_group_state(update.effective_chat.id, True, context)
        last_state[update.effective_chat.id] = True
        last_applied_at[update.effective_chat.id] = datetime.now(TIMEZONE)
        await update.effective_message.reply_text("🟢 Group opened.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def pause_cmd(update, context):
    if not await admin_only(update, context): return
    set_group_value(update.effective_chat.id, "paused", True)
    await update.effective_message.reply_text("⏸ Auto schedule paused.")


async def resume_cmd(update, context):
    if not await admin_only(update, context): return
    chat_id = update.effective_chat.id
    set_group_value(chat_id, "paused", False)
    last_state.pop(chat_id, None); last_applied_at.pop(chat_id, None)
    try:
        await sync_one(chat_id, context, force=True)
        await update.effective_message.reply_text("▶️ Auto schedule resumed.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def get_replied_target(update, context):
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        return msg.reply_to_message.from_user
    if context.args and context.args[0].isdigit():
        try:
            member = await context.bot.get_chat_member(update.effective_chat.id, int(context.args[0]))
            return member.user
        except Exception: pass
    await msg.reply_text("Target member ke message par reply karke command use karein.")
    return None


async def ensure_target_not_admin(chat_id, user_id, context):
    member = await context.bot.get_chat_member(chat_id, user_id)
    if member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        raise RuntimeError("Group admins ko is command se change nahi kar sakte.")


async def ban_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await ensure_target_not_admin(update.effective_chat.id, target.id, context)
        await check_bot_admin(update.effective_chat.id, context)
        await context.bot.ban_chat_member(update.effective_chat.id, target.id)
        await update.effective_message.reply_text(f"🚫 {target.mention_html()} banned.", parse_mode="HTML")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def unban_cmd(update, context):
    if not await admin_only(update, context): return
    msg = update.effective_message
    target_id = None
    target_name = None
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target_id = msg.reply_to_message.from_user.id
        target_name = msg.reply_to_message.from_user.full_name
    elif context.args and context.args[0].isdigit():
        target_id = int(context.args[0])
        target_name = str(target_id)
    if not target_id:
        await msg.reply_text("Banned user ke ID ke saath /unban USER_ID use karein.")
        return
    try:
        await context.bot.unban_chat_member(update.effective_chat.id, target_id, only_if_banned=True)
        await msg.reply_text(f"✅ {target_name} unbanned.")
    except Exception as exc: await msg.reply_text(f"❌ {exc}")


async def mute_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await ensure_target_not_admin(update.effective_chat.id, target.id, context)
        await check_bot_admin(update.effective_chat.id, context)
        await context.bot.restrict_chat_member(update.effective_chat.id, target.id, ChatPermissions(can_send_messages=False, can_send_audios=False, can_send_documents=False, can_send_photos=False, can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False, can_send_polls=False, can_send_other_messages=False, can_add_web_page_previews=False), use_independent_chat_permissions=True)
        await update.effective_message.reply_text(f"🔇 {target.full_name} muted.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def unmute_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await context.bot.restrict_chat_member(update.effective_chat.id, target.id, ChatPermissions(can_send_messages=True, can_send_audios=True, can_send_documents=True, can_send_photos=True, can_send_videos=True, can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True, can_add_web_page_previews=True), use_independent_chat_permissions=True)
        await update.effective_message.reply_text(f"🔊 {target.full_name} unmuted.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def kick_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await ensure_target_not_admin(update.effective_chat.id, target.id, context)
        await context.bot.ban_chat_member(update.effective_chat.id, target.id)
        await context.bot.unban_chat_member(update.effective_chat.id, target.id, only_if_banned=True)
        await update.effective_message.reply_text(f"👢 {target.full_name} removed from group.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def warn_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await ensure_target_not_admin(update.effective_chat.id, target.id, context)
        with connect() as con:
            con.execute("INSERT INTO warnings(chat_id,user_id,count) VALUES(?,?,1) ON CONFLICT(chat_id,user_id) DO UPDATE SET count=count+1", (update.effective_chat.id,target.id))
            count = con.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?", (update.effective_chat.id,target.id)).fetchone()[0]
        if count >= WARN_LIMIT:
            await context.bot.restrict_chat_member(update.effective_chat.id, target.id, ChatPermissions(can_send_messages=False))
            await update.effective_message.reply_text(f"⚠️ {target.full_name}: {count}/{WARN_LIMIT} warnings. Member muted.")
        else:
            await update.effective_message.reply_text(f"⚠️ {target.full_name}: warning {count}/{WARN_LIMIT}.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def warnings_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    with connect() as con:
        row = con.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?", (update.effective_chat.id,target.id)).fetchone()
    await update.effective_message.reply_text(f"{target.full_name}: {row['count'] if row else 0}/{WARN_LIMIT} warnings.")


async def resetwarns_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    with connect() as con: con.execute("DELETE FROM warnings WHERE chat_id=? AND user_id=?", (update.effective_chat.id,target.id))
    await update.effective_message.reply_text(f"✅ {target.full_name} ke warnings reset.")


async def purge_cmd(update, context):
    if not await admin_only(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Jis message se purge start karna hai, us par reply karke /purge use karein."); return
    start_id = msg.reply_to_message.message_id
    end_id = msg.message_id
    if end_id - start_id > PURGE_LIMIT:
        start_id = end_id - PURGE_LIMIT
    deleted, failed = 0, 0
    for mid in range(start_id, end_id + 1):
        try:
            await context.bot.delete_message(msg.chat_id, mid); deleted += 1
        except Exception: failed += 1
    try:
        note = await msg.reply_text(f"🧹 Purge complete: {deleted} messages deleted.")
        context.job_queue.run_once(lambda c: c.bot.delete_message(msg.chat_id, note.message_id), 5)
    except Exception: pass


async def del_cmd(update, context):
    if not await admin_only(update, context): return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Message par reply karke /del use karein."); return
    try:
        await context.bot.delete_message(msg.chat_id, msg.reply_to_message.message_id)
        await context.bot.delete_message(msg.chat_id, msg.message_id)
    except Exception as exc: await msg.reply_text(f"❌ {exc}")


async def pin_cmd(update, context):
    if not await admin_only(update, context): return
    msg = update.effective_message
    target = msg.reply_to_message
    if not target:
        await msg.reply_text("Message par reply karke /pin use karein."); return
    try:
        await context.bot.pin_chat_message(msg.chat_id, target.message_id)
        await msg.reply_text("📌 Message pinned.")
    except Exception as exc: await msg.reply_text(f"❌ {exc}")


async def unpin_cmd(update, context):
    if not await admin_only(update, context): return
    try:
        if update.effective_message.reply_to_message:
            await context.bot.unpin_chat_message(update.effective_chat.id, update.effective_message.reply_to_message.message_id)
        else:
            await context.bot.unpin_chat_message(update.effective_chat.id)
        await update.effective_message.reply_text("📌 Message unpinned.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def promote_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, target.id, can_manage_chat=True, can_delete_messages=True, can_restrict_members=True, can_invite_users=True, can_pin_messages=True, can_manage_topics=True)
        await update.effective_message.reply_text(f"⬆️ {target.full_name} promoted.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def demote_cmd(update, context):
    if not await admin_only(update, context): return
    target = await get_replied_target(update, context)
    if not target: return
    try:
        await context.bot.promote_chat_member(update.effective_chat.id, target.id, can_manage_chat=False, can_delete_messages=False, can_manage_video_chats=False, can_restrict_members=False, can_promote_members=False, can_change_info=False, can_invite_users=False, can_pin_messages=False, can_manage_topics=False)
        await update.effective_message.reply_text(f"⬇️ {target.full_name} demoted.")
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def admins_cmd(update, context):
    try:
        admins = await context.bot.get_chat_administrators(update.effective_chat.id)
        lines = ["👮 Group admins:"] + [f"• {a.user.full_name}" for a in admins]
        await update.effective_message.reply_text("\n".join(lines))
    except Exception as exc: await update.effective_message.reply_text(f"❌ {exc}")


async def setrules_cmd(update, context):
    if not await admin_only(update, context): return
    text = " ".join(context.args).strip()
    if not text:
        await update.effective_message.reply_text("Use: /setrules Group rules yahan likhein"); return
    ensure_group(update.effective_chat.id)
    with connect() as con: con.execute("UPDATE moderation_settings SET rules=? WHERE chat_id=?", (text,update.effective_chat.id))
    await update.effective_message.reply_text("✅ Group rules saved.")


async def rules_cmd(update, context):
    s = get_mod_settings(update.effective_chat.id)
    await update.effective_message.reply_text(s["rules"] or "Group rules abhi set nahi hain. Admin /setrules se add kar sakta hai.")


async def welcome_cmd(update, context):
    if not await admin_only(update, context): return
    if len(context.args) != 1 or context.args[0].lower() not in ("on","off"):
        await update.effective_message.reply_text("Use: /welcome on ya /welcome off"); return
    with connect() as con: con.execute("UPDATE moderation_settings SET welcome=? WHERE chat_id=?", (context.args[0].lower()=="on",update.effective_chat.id))
    await update.effective_message.reply_text(f"✅ Welcome {context.args[0].upper()}.")


async def antilink_cmd(update, context):
    if not await admin_only(update, context): return
    if len(context.args) != 1 or context.args[0].lower() not in ("on","off"):
        await update.effective_message.reply_text("Use: /antilink on ya /antilink off"); return
    with connect() as con: con.execute("UPDATE moderation_settings SET antilink=? WHERE chat_id=?", (context.args[0].lower()=="on",update.effective_chat.id))
    await update.effective_message.reply_text(f"✅ Anti-link {context.args[0].upper()}.")


async def filter_cmd(update, context):
    if not await admin_only(update, context): return
    raw = " ".join(context.args)
    if "|" not in raw:
        await update.effective_message.reply_text("Use: /filter keyword | reply text"); return
    keyword, response = [x.strip() for x in raw.split("|",1)]
    if not keyword or not response:
        await update.effective_message.reply_text("Keyword aur response dono likhein."); return
    with connect() as con: con.execute("INSERT INTO filters(chat_id,keyword,response) VALUES(?,?,?) ON CONFLICT(chat_id,keyword) DO UPDATE SET response=excluded.response", (update.effective_chat.id,keyword.lower(),response))
    await update.effective_message.reply_text(f"✅ Filter '{keyword}' saved.")


async def stopfilter_cmd(update, context):
    if not await admin_only(update, context): return
    keyword = " ".join(context.args).strip().lower()
    if not keyword:
        await update.effective_message.reply_text("Use: /stopfilter keyword"); return
    with connect() as con: cur = con.execute("DELETE FROM filters WHERE chat_id=? AND keyword=?", (update.effective_chat.id,keyword))
    await update.effective_message.reply_text("🗑 Filter removed." if cur.rowcount else "Filter nahi mila.")


async def filters_cmd(update, context):
    with connect() as con: rows = con.execute("SELECT keyword FROM filters WHERE chat_id=? ORDER BY keyword", (update.effective_chat.id,)).fetchall()
    await update.effective_message.reply_text("Filters:\n" + ("\n".join("• "+r["keyword"] for r in rows) if rows else "No filters."))


async def save_cmd(update, context):
    if not await admin_only(update, context): return
    raw = " ".join(context.args)
    if "|" not in raw:
        await update.effective_message.reply_text("Use: /save note-name | note content"); return
    name, content = [x.strip() for x in raw.split("|",1)]
    if not name or not content:
        await update.effective_message.reply_text("Name aur content dono required."); return
    with connect() as con: con.execute("INSERT INTO notes(chat_id,name,content) VALUES(?,?,?) ON CONFLICT(chat_id,name) DO UPDATE SET content=excluded.content", (update.effective_chat.id,name.lower(),content))
    await update.effective_message.reply_text(f"✅ Note '{name}' saved.")


async def get_cmd(update, context):
    name = " ".join(context.args).strip().lower()
    if not name:
        await update.effective_message.reply_text("Use: /get note-name"); return
    with connect() as con: row = con.execute("SELECT content FROM notes WHERE chat_id=? AND name=?", (update.effective_chat.id,name)).fetchone()
    await update.effective_message.reply_text(row["content"] if row else "Note nahi mila.")


async def notes_cmd(update, context):
    with connect() as con: rows = con.execute("SELECT name FROM notes WHERE chat_id=? ORDER BY name", (update.effective_chat.id,)).fetchall()
    await update.effective_message.reply_text("Saved notes:\n" + ("\n".join("• "+r["name"] for r in rows) if rows else "No notes."))


async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    s = get_mod_settings(chat_id)
    if s["welcome"]:
        for user in update.effective_message.new_chat_members:
            if user.id != context.bot.id:
                await update.effective_message.reply_text(f"Welcome {user.mention_html()}!", parse_mode="HTML")


async def moderate_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text or not update.effective_chat: return
    if msg.text.startswith("!"):
        return
    chat_id = update.effective_chat.id
    ensure_group(chat_id)
    user = update.effective_user
    if not user: return
    try:
        member = await context.bot.get_chat_member(chat_id,user.id)
        is_admin = member.status in (ChatMemberStatus.ADMINISTRATOR,ChatMemberStatus.OWNER)
    except Exception:
        is_admin = False
    if is_admin: return
    mod = get_mod_settings(chat_id)
    if mod["antilink"] and re.search(r"(https?://|www\.|t\.me/|telegram\.me/)",msg.text,re.I):
        try:
            await msg.delete()
            await context.bot.send_message(chat_id,"🚫 Links are not allowed in this group.")
        except Exception: log.exception("Anti-link action failed")
        return
    with connect() as con:
        rows = con.execute("SELECT keyword,response FROM filters WHERE chat_id=?",(chat_id,)).fetchall()
    lowered = msg.text.lower()
    for row in rows:
        if row["keyword"] in lowered:
            await msg.reply_text(row["response"])
            break


# Bang-command adapter: lets !lock, !purge, etc. call the same handlers as slash commands.
BANG_COMMANDS = {}

async def bang_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text or not msg.text.startswith("!"): return
    parts = msg.text[1:].split()
    if not parts: return
    name = parts[0].lower()
    callback = BANG_COMMANDS.get(name)
    if not callback: return
    context.args = parts[1:]
    await callback(update, context)


async def post_init(app):
    init_db()
    app.job_queue.run_repeating(scheduler, interval=CHECK_EVERY_SECONDS, first=2, name="scheduler")
    log.info("Started in timezone %s", TIMEZONE)


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable missing.")
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    handlers = {
        "start":start,"help":start,"addtime":addtime,"deltime":deltime,"schedule":schedule_cmd,
        "status":status_cmd,"settings":settings_cmd,"set":set_cmd,"lock":lock_cmd,"unlock":unlock_cmd,
        "pause":pause_cmd,"resume":resume_cmd,"ban":ban_cmd,"unban":unban_cmd,"mute":mute_cmd,
        "unmute":unmute_cmd,"kick":kick_cmd,"warn":warn_cmd,"warnings":warnings_cmd,
        "resetwarns":resetwarns_cmd,"purge":purge_cmd,"del":del_cmd,"pin":pin_cmd,"unpin":unpin_cmd,
        "promote":promote_cmd,"demote":demote_cmd,"admins":admins_cmd,"rules":rules_cmd,
        "setrules":setrules_cmd,"welcome":welcome_cmd,"antilink":antilink_cmd,"filter":filter_cmd,
        "stopfilter":stopfilter_cmd,"filters":filters_cmd,"save":save_cmd,"get":get_cmd,"notes":notes_cmd,
    }
    for command, callback in handlers.items():
        app.add_handler(CommandHandler(command, callback))
    global BANG_COMMANDS
    BANG_COMMANDS = handlers
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bang_dispatch), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, moderate_message), group=2)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
