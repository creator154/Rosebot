GROUP MANAGEMENT BOT

Features
- Existing daily group open/lock schedules, per-group settings, pause/resume.
- / and ! command prefixes for supported commands.
- Moderation: lock, unlock, purge, del, ban, unban, mute, unmute, kick, warn, warnings, resetwarns.
- Admin tools: pin, unpin, promote, demote, admins.
- Group tools: rules, welcome toggle, anti-link toggle, keyword filters, notes.

Heroku Config Vars
BOT_TOKEN=your_new_bot_token
TIMEZONE=Asia/Kolkata
CHECK_EVERY_SECONDS=15
DATABASE_PATH=bot_data.db

Deploy
1. Add bot.py, requirements.txt, Procfile and runtime.txt to your repo.
2. Deploy as a Worker process.
3. Make the bot admin in the group and grant required permissions (restrict members, delete messages, pin messages, promote members as needed).
4. Use /start in the group.

Command examples
/addtime 05:00AM 08:00AM
/purge (reply to the first message in the range)
!purge (same reply-based usage)
/warn (reply to a member)
/ban (reply to a member)
/antilink on
/welcome off
/setrules Be respectful.
/filter hello | Hi there!
/save timetable | Study at 5 AM
/get timetable

Important
- /purge and !purge require replying to the earliest message to delete; max 100 messages per run.
- User-target moderation commands work by replying to that member's message. For unban, reply to a message from the user if available.
- SQLite on a standard Heroku dyno is ephemeral. Attach persistent storage or migrate the database to PostgreSQL before relying on schedules/settings across dyno replacement/restarts.
- Telegram Bot API deletion is limited by Telegram's message-age and admin-permission rules.
- Review permissions before granting admin rights. Keep your bot token secret; if it was ever posted publicly, revoke it with BotFather and set a new token.
