import asyncio
import io
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta, timezone
from html import escape, unescape

from dotenv import load_dotenv
from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError, BadRequest, Forbidden, RetryAfter, NetworkError
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ChatMemberHandler, TypeHandler, ContextTypes, ApplicationHandlerStop, filters,
)

try:
    from PIL import Image, ImageFilter, ImageOps
    HAVE_PIL = True
except ImportError:  # photos fall back to a locked card without Pillow
    HAVE_PIL = False

load_dotenv()
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("drops-bot")

TOKEN              = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID           = int(os.getenv("OWNER_ID", "0"))
ADMIN_GROUP_ID     = int(os.getenv("ADMIN_GROUP_ID", "0"))
PUBLIC_CHANNEL_ID  = os.getenv("PUBLIC_CHANNEL_ID", "").strip()
PRIVATE_CHANNEL_ID = os.getenv("PRIVATE_CHANNEL_ID", "").strip()
REVIEW_CHANNEL_ID  = os.getenv("REVIEW_CHANNEL_ID", "").strip()   # optional
DB_PATH            = os.getenv("DB_PATH", "drops.sqlite3")
BUILD              = "2026-12-19-r18"   # shown by /version so you can tell which file is running
BACKUP_HOURS       = float(os.getenv("BACKUP_HOURS", "0") or 0)   # 0 = only on /backup

INVITE_TTL_SECONDS    = 15 * 60
MAX_REQUIRED_CHANNELS = 6
MAX_STRIKES           = 2                 # anti-share strikes before access is revoked
MAX_BLUR_BYTES        = 10 * 1024 * 1024  # biggest image file the bot will blur

if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN in your .env file.")
if not PUBLIC_CHANNEL_ID or not PRIVATE_CHANNEL_ID:
    raise RuntimeError("Set PUBLIC_CHANNEL_ID and PRIVATE_CHANNEL_ID in .env.")


def as_chat_id(value):
    value = str(value).strip()
    if value.lstrip("-").isdigit():
        return int(value)
    return value


PUBLIC_CHAT  = as_chat_id(PUBLIC_CHANNEL_ID)
PRIVATE_CHAT = as_chat_id(PRIVATE_CHANNEL_ID)
REVIEW_CHAT  = as_chat_id(REVIEW_CHANNEL_ID) if REVIEW_CHANNEL_ID else None


def bot_link(bot):
    return f"https://t.me/{bot.username}?start=drop"


# Database

def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS admins(
            user_id INTEGER PRIMARY KEY, added_by INTEGER, added_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS required_channels(
            chat_id    TEXT PRIMARY KEY,
            title      TEXT NOT NULL,
            username   TEXT,
            invite_url TEXT,
            added_at   INTEGER
        );
        CREATE TABLE IF NOT EXISTS users(
            user_id    INTEGER PRIMARY KEY,
            username   TEXT,
            first_name TEXT,
            started_at INTEGER,
            last_seen  INTEGER,
            blocked_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS invites(
            invite_link TEXT PRIMARY KEY,
            user_id     INTEGER,
            created_at  INTEGER,
            expires_at  INTEGER,
            joined_at   INTEGER,
            revoked_at  INTEGER
        );
        CREATE TABLE IF NOT EXISTS joins(
            user_id     INTEGER,
            chat_id     TEXT,
            joined_at   INTEGER,
            invite_link TEXT,
            PRIMARY KEY(user_id, chat_id)
        );
        CREATE TABLE IF NOT EXISTS events(
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER,
            event      TEXT,
            detail     TEXT,
            created_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS contact_threads(
            admin_msg_id INTEGER PRIMARY KEY,
            user_id      INTEGER,
            created_at   INTEGER
        );
        CREATE TABLE IF NOT EXISTS requests(
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER,
            text         TEXT,
            status       TEXT DEFAULT 'open',
            created_at   INTEGER,
            handled_by   INTEGER,
            handled_at   INTEGER,
            admin_msg_id INTEGER,
            footer_text  TEXT,
            note         TEXT,
            note_state   TEXT
        );
        CREATE TABLE IF NOT EXISTS drop_previews(
            admin_msg_id INTEGER PRIMARY KEY,
            preview_id   INTEGER,
            created_at   INTEGER
        );
        CREATE TABLE IF NOT EXISTS drops(
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            kind           TEXT,
            requested      INTEGER DEFAULT 0,
            private_msg_id INTEGER,
            created_at     INTEGER
        );
        CREATE TABLE IF NOT EXISTS reviews(
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            drop_id        INTEGER,
            user_id        INTEGER,
            rating         INTEGER,
            text           TEXT,
            created_at     INTEGER,
            channel_msg_id INTEGER,
            admin_msg_id   INTEGER
        );
        DROP INDEX IF EXISTS reviews_one_per_drop;
        CREATE UNIQUE INDEX IF NOT EXISTS reviews_one_per_drop2
            ON reviews(drop_id, user_id) WHERE drop_id > 0;
        CREATE TABLE IF NOT EXISTS album_items(
            media_group_id TEXT,
            msg_id         INTEGER,
            kind           TEXT,
            name           TEXT,
            size           INTEGER,
            mime           TEXT,
            caption        TEXT,
            created_at     INTEGER,
            PRIMARY KEY(media_group_id, msg_id)
        );
        CREATE TABLE IF NOT EXISTS appeals(
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER,
            text         TEXT,
            status       TEXT DEFAULT 'open',
            created_at   INTEGER,
            handled_by   INTEGER,
            admin_msg_id INTEGER
        );
        """)

        try:
            c.execute("ALTER TABLE required_channels ADD COLUMN invite_url TEXT")
        except Exception:
            pass

        # member tracking columns
        cols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        for name, typ in {
            "last_name": "TEXT", "language": "TEXT", "is_premium": "INTEGER DEFAULT 0",
            "first_seen": "INTEGER", "msg_count": "INTEGER DEFAULT 0",
            "in_private": "INTEGER DEFAULT 0", "joined_private_at": "INTEGER",
            "left_private_at": "INTEGER", "kick_reason": "TEXT",
            "strikes": "INTEGER DEFAULT 0",
            "banned_at": "INTEGER", "ban_reason": "TEXT",
            "reply_ok": "INTEGER DEFAULT 1",
        }.items():
            if name not in cols:
                c.execute(f"ALTER TABLE users ADD COLUMN {name} {typ}")

        # Older databases can have a requests table from an earlier version of the bot.
        # CREATE TABLE IF NOT EXISTS never adds columns, so make sure every one exists.
        rcols = {r["name"] for r in c.execute("PRAGMA table_info(requests)")}
        for name, typ in {
            "user_id": "INTEGER", "text": "TEXT", "status": "TEXT DEFAULT 'open'",
            "created_at": "INTEGER", "handled_by": "INTEGER", "handled_at": "INTEGER",
            "admin_msg_id": "INTEGER", "footer_text": "TEXT", "note": "TEXT",
            "note_state": "TEXT", "dm_sent": "INTEGER DEFAULT 1",
        }.items():
            if name not in rcols:
                c.execute(f"ALTER TABLE requests ADD COLUMN {name} {typ}")

        tcols = {r["name"] for r in c.execute("PRAGMA table_info(contact_threads)")}
        for name, typ in {"kind": "TEXT", "ticket": "INTEGER",
                          "closed": "INTEGER DEFAULT 0", "preview": "TEXT"}.items():
            if name not in tcols:
                c.execute(f"ALTER TABLE contact_threads ADD COLUMN {name} {typ}")


def event(user_id, name, detail=""):
    with db() as c:
        c.execute(
            "INSERT INTO events(user_id,event,detail,created_at) VALUES(?,?,?,?)",
            (user_id, name, str(detail)[:1000], int(time.time()))
        )


# Helpers and auth

def is_owner(user_id): return user_id == OWNER_ID


def is_admin(user_id):
    if is_owner(user_id):
        return True
    with db() as c:
        return c.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone() is not None


def group_only(update):
    return bool(update.effective_chat and update.effective_chat.id == ADMIN_GROUP_ID)


def is_in(m):
    """True if this ChatMember is currently inside the chat."""
    return m.status in (
        ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER
    ) or (m.status == ChatMemberStatus.RESTRICTED and getattr(m, "is_member", False))


async def admin_guard(update, context, owner=False, group=True):
    u = update.effective_user
    check = is_owner if owner else is_admin
    if not u or not check(u.id):
        if update.callback_query:
            await update.callback_query.answer("No access.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("No access.")
        return False
    if group and not group_only(update):
        if update.callback_query:
            await update.callback_query.answer(
                "This only works inside the admin group.", show_alert=True
            )
        elif update.effective_message:
            await update.effective_message.reply_text(
                "This command only works inside the admin group."
            )
        return False
    return True


def fmt_time(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def ft(ts):
    return fmt_time(ts) if ts else "-"


# User labels: always @username plus id

def id_html(uid, link=True):
    """The id as a tap-to-open profile link (or a plain copyable id when link=False)."""
    return f'<a href="tg://user?id={uid}">{uid}</a>' if link else f"<code>{uid}</code>"


def label_user(u, html=False, link=True):
    """Label from a Telegram User object."""
    name = f"@{u.username}" if u.username else "no username"
    return f"{escape(name)} ({id_html(u.id, link)})" if html else f"{name} ({u.id})"


def label(uid, html=False):
    """Label from a bare user id, looking the username up in the database."""
    with db() as c:
        r = c.execute("SELECT username FROM users WHERE user_id=?", (uid,)).fetchone()
    name = f"@{r['username']}" if r and r["username"] else "no username"
    return f"{escape(name)} ({id_html(uid)})" if html else f"{name} ({uid})"


async def admin_log(bot, text):
    """Post a log line to the admin group."""
    if not ADMIN_GROUP_ID:
        return
    try:
        await bot.send_message(ADMIN_GROUP_ID, text, parse_mode=ParseMode.HTML)
    except TelegramError as e:
        log.warning("Admin log failed: %s", e)


# Scan everything

def upsert_user(u, msg=False):
    if not u or u.is_bot:
        return
    now = int(time.time())
    with db() as c:
        c.execute(
            """INSERT INTO users(user_id,username,first_name,last_name,language,
                                 is_premium,first_seen,last_seen,msg_count)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
               username=excluded.username, first_name=excluded.first_name,
               last_name=excluded.last_name, language=excluded.language,
               is_premium=excluded.is_premium, last_seen=excluded.last_seen,
               first_seen=COALESCE(users.first_seen, excluded.first_seen),
               msg_count=users.msg_count+?""",
            (u.id, u.username or "", u.first_name or "", u.last_name or "",
             u.language_code or "", int(bool(u.is_premium)), now, now,
             int(msg), int(msg)))


async def track_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    upsert_user(update.effective_user, msg=update.message is not None)


# Required channels

def get_required_channels():
    with db() as c:
        return c.execute("SELECT * FROM required_channels ORDER BY added_at").fetchall()


def channel_join_url(ch):
    if ch["invite_url"]:
        return ch["invite_url"]
    if ch["username"]:
        return f"https://t.me/{ch['username']}"
    return None


# /start and the join gate

START_OUTCOMES = {
    "revoked": "access revoked (too many strikes)",
    "already": "already in the private channel",
    "ok":      "invite link sent",
    "error":   "invite link failed",
    "gate":    "asked to join the required channels",
}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = context.args[0] if context.args else ""
    # Review button under a private drop: t.me/bot?start=rev_<drop id>
    if arg.startswith("rev_") and arg[4:].isdigit():
        await begin_review(update, context, int(arg[4:]))
        return
    await access_flow(update, context)


async def access_flow(update, context):
    user = update.effective_user
    if not user:
        return
    now = int(time.time())
    with db() as c:
        c.execute(
            """INSERT INTO users(user_id,username,first_name,started_at,last_seen)
               VALUES(?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
               username=excluded.username, first_name=excluded.first_name,
               started_at=COALESCE(users.started_at, excluded.started_at),
               last_seen=excluded.last_seen,
               blocked_at=NULL""",
            (user.id, user.username or "", user.first_name or "", now, now))
        row = c.execute("SELECT strikes FROM users WHERE user_id=?", (user.id,)).fetchone()
    event(user.id, "started_bot")

    async def log_start(outcome):
        await admin_log(
            context.bot,
            f"▶️ /start by {label_user(user, True)}\nResult: {START_OUTCOMES[outcome]}"
        )

    if row and (row["strikes"] or 0) >= MAX_STRIKES and not is_admin(user.id):
        await update.effective_message.reply_text(
            REVOKED_TEXT, reply_markup=support_button_markup())
        await log_start("revoked")
        return

    # Already in the private channel? Say so instead of making a new link.
    try:
        m = await context.bot.get_chat_member(PRIVATE_CHAT, user.id)
        if is_in(m):
            link = latest_drop_link()
            await update.effective_message.reply_text(
                ("You're already in the private channel. Tap below to jump to the latest "
                 "drop.\n\nNeed something else? Pick one below.") if link else
                "You're already in the private channel.\n\nNeed something? Pick one below.",
                reply_markup=member_markup(link))
            await log_start("already")
            return
    except TelegramError:
        pass

    outcome = await show_gate(update, context)
    await log_start(outcome)


async def show_gate(update, context):
    """Returns the outcome key used by the /start log."""
    channels = get_required_channels()
    if not channels:
        return await issue_invite(update, context)

    user = update.effective_user
    rows = []
    missing_url = []
    all_joined = True

    for ch in channels:
        already_in = False
        try:
            member = await context.bot.get_chat_member(as_chat_id(ch["chat_id"]), user.id)
            already_in = is_in(member)
        except (TelegramError, BadRequest):
            pass

        if already_in:
            rows.append([InlineKeyboardButton(
                f"✅ {ch['title'][:45]}", callback_data="already_joined")])
        else:
            all_joined = False
            url = channel_join_url(ch)
            if url:
                rows.append([InlineKeyboardButton(ch["title"][:45], url=url)])
            else:
                missing_url.append(ch["title"])

    if all_joined:
        return await issue_invite(update, context)

    rows.append([InlineKeyboardButton("Done, check me", callback_data="verify")])
    markup = InlineKeyboardMarkup(rows)

    text = "Join the channel(s) below to get the private channel link."
    if missing_url:
        text += (
            f"\n\n⚠️ No link for: {', '.join(escape(x) for x in missing_url)}. Use /contact to reach the admins."
        )

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    else:
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    return "gate"


async def verify_membership(user_id, context):
    missing = []
    for ch in get_required_channels():
        chat_id = as_chat_id(ch["chat_id"])
        try:
            member = await context.bot.get_chat_member(chat_id, user_id)
            if not is_in(member):
                missing.append(ch["title"])
        except (TelegramError, BadRequest) as e:
            log.warning("Membership check failed for %s in %s: %s",
                        label(user_id), ch["chat_id"], e)
            missing.append(ch["title"] + " (couldn't verify, use /contact)")
    return missing


async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    missing = await verify_membership(q.from_user.id, context)
    if missing:
        await q.answer(
            "You haven't joined: " + ", ".join(missing) + ". Join and try again.",
            show_alert=True
        )
        event(q.from_user.id, "verification_failed", ", ".join(missing))
        return
    await q.answer()
    event(q.from_user.id, "verification_passed")
    await issue_invite(update, context)


async def issue_invite(update, context):
    """Returns 'ok', 'error' or 'revoked'."""
    user = update.effective_user

    # Safety net: revoked users can't get links even from an old button
    with db() as c:
        row = c.execute("SELECT strikes FROM users WHERE user_id=?", (user.id,)).fetchone()
    if row and (row["strikes"] or 0) >= MAX_STRIKES and not is_admin(user.id):
        if update.callback_query:
            await update.callback_query.edit_message_text(
                REVOKED_TEXT, reply_markup=support_button_markup())
        else:
            await update.effective_message.reply_text(
                REVOKED_TEXT, reply_markup=support_button_markup())
        return "revoked"

    try:
        link_obj = await context.bot.create_chat_invite_link(
            chat_id=PRIVATE_CHAT,
            member_limit=1,
            expire_date=datetime.now(timezone.utc) + timedelta(seconds=INVITE_TTL_SECONDS),
            name=f"user-{user.id}-{int(time.time())}",
        )
        link = link_obj.invite_link
        now = int(time.time())
        with db() as c:
            c.execute(
                "INSERT INTO invites(invite_link,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                (link, user.id, now, now + INVITE_TTL_SECONDS)
            )
        event(user.id, "invite_generated", link)
        text = (
            "Here's your link to the private channel.\n\n"
            "⚠️ One-time use and personal to you. It expires in 15 minutes. "
            "If someone else uses it, your access gets revoked."
        )
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("Join", url=link)]])
        if update.callback_query:
            await update.callback_query.edit_message_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
        else:
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
        return "ok"
    except TelegramError as e:
        log.exception("Could not create private invite for %s", label_user(user))
        msg = "Couldn't generate a link right now. Tap below to reach the admins."
        if update.callback_query:
            await update.callback_query.edit_message_text(
                msg, reply_markup=support_button_markup())
        else:
            await update.effective_message.reply_text(
                msg, reply_markup=support_button_markup())
        event(user.id, "invite_error", str(e))
        return "error"


# Channel management

async def add_required(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context, owner=True):
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text(
            "Usage:\n"
            "Public:  <code>/addrequired @username</code>\n"
            "Private: <code>/addrequired -100xxxxxxx https://t.me/+xxxx</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if len(get_required_channels()) >= MAX_REQUIRED_CHANNELS:
        await update.effective_message.reply_text("Already at the 6-channel limit.")
        return

    channel_arg = args[0]
    invite_url = args[1] if len(args) >= 2 else None

    if invite_url and not (invite_url.startswith("https://t.me/") or invite_url.startswith("http://t.me/")):
        await update.effective_message.reply_text(
            "That invite URL doesn't look right. Should start with <code>https://t.me/</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        chat = await context.bot.get_chat(as_chat_id(channel_arg))

        try:
            bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
            if bot_member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                await update.effective_message.reply_text(
                    "Bot isn't an admin in that channel. Add it as admin first."
                )
                return
        except TelegramError:
            await update.effective_message.reply_text(
                "Couldn't check bot status in that channel. Make sure it's an admin there."
            )
            return

        join_url = invite_url or (f"https://t.me/{chat.username}" if chat.username else None)

        with db() as c:
            c.execute(
                "INSERT OR REPLACE INTO required_channels(chat_id,title,username,invite_url,added_at) "
                "VALUES(?,?,?,?,?)",
                (
                    str(chat.id),
                    chat.title or chat.full_name or str(chat.id),
                    chat.username or "",
                    invite_url or "",
                    int(time.time()),
                )
            )

        event(update.effective_user.id, "required_channel_added", f"{chat.id} {chat.title}")

        url_line = f"Link: {join_url}" if join_url else "⚠️ No join URL, users won't get a button."
        await update.effective_message.reply_text(
            f"Added <b>{escape(chat.title or str(chat.id))}</b>\n"
            f"ID: <code>{chat.id}</code>\n{url_line}",
            parse_mode=ParseMode.HTML,
        )

    except TelegramError as e:
        await update.effective_message.reply_text(
            f"Failed: {escape(str(e))}\n\n"
            "Make sure the bot is admin there, and use the numeric ID for private channels.\n"
            "Get the ID by forwarding a message from the channel to @userinfobot.",
            parse_mode=ParseMode.HTML,
        )


async def remove_required(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context, owner=True):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /removerequired <channel_id>")
        return
    with db() as c:
        cur = c.execute("DELETE FROM required_channels WHERE chat_id=?", (context.args[0],))
    await update.effective_message.reply_text(
        "Removed." if cur.rowcount else "ID not found. Check /listrequired for the exact ID."
    )
    event(update.effective_user.id, "required_channel_removed", context.args[0])


async def list_required(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    channels = get_required_channels()
    if not channels:
        await update.effective_message.reply_text("No required channels set.")
        return
    lines = []
    for ch in channels:
        url = channel_join_url(ch)
        url_txt = f"\n   {url}" if url else "\n   ⚠️ no join URL"
        lines.append(f"• <b>{escape(ch['title'])}</b>, <code>{ch['chat_id']}</code>{url_txt}")
    await update.effective_message.reply_text(
        "\n\n".join(lines), parse_mode=ParseMode.HTML,
    )


# Admin management

async def addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context, owner=True):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /addadmin <user_id>")
        return
    uid = int(context.args[0])
    if uid == OWNER_ID:
        await update.effective_message.reply_text("That's the owner.")
        return
    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO admins(user_id,added_by,added_at) VALUES(?,?,?)",
            (uid, update.effective_user.id, int(time.time()))
        )
    event(update.effective_user.id, "admin_added", label(uid))
    await update.effective_message.reply_text(
        f"Added admin: {label(uid, True)}", parse_mode=ParseMode.HTML
    )


async def removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context, owner=True):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /removeadmin <user_id>")
        return
    uid = int(context.args[0])
    with db() as c:
        cur = c.execute("DELETE FROM admins WHERE user_id=?", (uid,))
    event(update.effective_user.id, "admin_removed", label(uid))
    await update.effective_message.reply_text(
        "Removed." if cur.rowcount else "Not found."
    )


async def listadmins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    with db() as c:
        admins = c.execute("SELECT user_id, added_at FROM admins ORDER BY added_at DESC").fetchall()
    lines = [f"Owner: {label(OWNER_ID, True)}"]
    lines += [f"• {label(a['user_id'], True)}, added {fmt_time(a['added_at'])}" for a in admins]
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode=ParseMode.HTML
    )


# /help

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    chat = update.effective_chat
    if not u or not chat:
        return

    if group_only(update) and is_admin(u.id):
        await update.effective_message.reply_text(
            "<b>Admin commands</b>\n\n"
            "/drop: reply to a message. Full copy goes to private (with a ⭐ review button), a preview goes to public\n"
            "/drop on an album: send several files together as an album (up to 10), reply /drop to any one of them. All files are dropped and the preview lists every file name\n"
            "/drop your teaser: same, but the public preview shows your teaser line\n"
            "/drop hide: for files, hides the filename in the preview\n"
            "/dropr: same as /drop, but the preview says it was requested\n"
            "/prv: reply to a drop's Done message to get its preview here again\n"
            "/say &lt;id or @username&gt; &lt;text&gt;: DM a user. Or reply to a message with "
            "<code>/say &lt;id or @username&gt;</code> to send that message (photos, files)\n"
            "/broadcast: reply to a message or add text, asks you to confirm, then sends to all users\n"
            "/reminder: asks you to confirm, then sends everyone the menu buttons\n"
            "/stats: quick numbers\n"
            "/whois &lt;id or @username&gt;: member details\n"
            "/listrequired: required channels\n"
            "/listadmins: admins\n"
            "/admpanel: admin panel\n"
            "/requests: open drop requests, with pages\n"
            "/tickets: unresolved support tickets, with pages\n"
            "/ban &lt;id or @username&gt; [reason]: ban from the bot and the private channel, they get an Appeal button\n"
            "/unban &lt;id or @username&gt;: lift a ban\n"
            "/version: which version of the bot file is running\n"
            "Reply to a support or review card in this group to answer the user\n\n"
            "<b>Owner only</b>\n"
            "/addrequired: add a required channel\n"
            "/removerequired: remove a required channel\n"
            "/addadmin &lt;id&gt;: add admin\n"
            "/removeadmin &lt;id&gt;: remove admin\n"
            "/pardon &lt;id&gt;: clear anti-share strikes\n"
            "/backup: send the database file to your private chat with the bot\n"
            "/restore: reply to a backup file to restore the database\n"
            "/recheck: test every user, refresh names, show blocked/left/channel numbers",
            parse_mode=ParseMode.HTML,
        )
    elif chat.type == "private":
        await update.effective_message.reply_text(
            "/start: get access to the private channel\n"
            "/ask: request a drop (members only)\n"
            "/contact: message the admins for support\n\n"
            "Or just tap a button below.",
            reply_markup=menu_markup())


# Admin panel

def panel_markup():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Stats",    callback_data="panel_stats"),
            InlineKeyboardButton("Channels", callback_data="panel_channels"),
        ],
        [
            InlineKeyboardButton("Admins",   callback_data="panel_admins"),
            InlineKeyboardButton("Logs",     callback_data="panel_logs"),
        ],
        [InlineKeyboardButton("Help",        callback_data="panel_help")],
    ])


async def admpanel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    await update.effective_message.reply_text(
        "<b>Admin Panel</b>",
        reply_markup=panel_markup(),
        parse_mode=ParseMode.HTML,
    )


async def panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    await q.answer()

    if q.data == "panel_stats":
        with db() as c:
            users   = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            invites = c.execute("SELECT COUNT(*) n FROM invites").fetchone()["n"]
            joins   = c.execute("SELECT COUNT(*) n FROM joins").fetchone()["n"]
            blocked = c.execute("SELECT COUNT(*) n FROM users WHERE blocked_at IS NOT NULL").fetchone()["n"]
        body = (
            f"Users: <b>{users}</b>\n"
            f"Invites generated: <b>{invites}</b>\n"
            f"Joined private: <b>{joins}</b>\n"
            f"Blocked bot: <b>{blocked}</b>"
        )

    elif q.data == "panel_channels":
        channels = get_required_channels()
        if channels:
            lines = []
            for ch in channels:
                url = channel_join_url(ch)
                url_txt = " ✓" if url else " ⚠️ no link"
                lines.append(f"• <b>{escape(ch['title'])}</b> <code>{ch['chat_id']}</code>{url_txt}")
            body = "\n".join(lines)
        else:
            body = "None set."
        body += "\n\n/addrequired  /removerequired  /listrequired"
        body += "\n\nReview channel: " + ("set ✓" if REVIEW_CHAT else "not set (REVIEW_CHANNEL_ID)")

    elif q.data == "panel_admins":
        with db() as c:
            admins = c.execute("SELECT user_id FROM admins ORDER BY added_at DESC").fetchall()
        body = f"Owner: {label(OWNER_ID, True)}\n"
        body += "\n".join(f"• {label(a['user_id'], True)}" for a in admins) or "No other admins."
        body += "\n\n/addadmin  /removeadmin  /listadmins"

    elif q.data == "panel_logs":
        with db() as c:
            logs = c.execute(
                "SELECT user_id,event,detail,created_at FROM events ORDER BY id DESC LIMIT 15"
            ).fetchall()
        body = "\n".join(
            f"{fmt_time(x['created_at'])} · "
            f"{label(x['user_id'], True) if x['user_id'] else '-'} · "
            f"{escape(x['event'])} {escape((x['detail'] or '')[:60])}"
            for x in logs
        ) or "Nothing yet."

    else:  # help
        body = (
            "<b>Bot needs to be admin in:</b>\n"
            "• Public channel: post messages\n"
            "• Private channel: post messages, invite users, ban users (used for kicks)\n"
            "• Review channel: post and delete messages\n"
            "• Every required channel: so it can verify membership and see joins and leaves\n\n"
            "<b>Posting a drop:</b>\n"
            "Reply to any message in this group with /drop. The full copy goes to the "
            "private channel with a ⭐ review button, and a preview goes to the public channel.\n"
            "Add your own teaser after the command: <code>/drop your teaser</code>\n"
            "Several files: send them together as an album (up to 10), then reply "
            "<code>/drop</code> to any one of them. All files are dropped and the preview "
            "lists every file name.\n"
            "For files, <code>/drop hide</code> hides the filename.\n"
            "Use <code>/dropr</code> instead of /drop when someone requested it, "
            "and the preview will say it was requested.\n"
            "Reply to the Done message with <code>/prv</code> to get the preview "
            "as a normal message here.\n\n"
            "<b>Reviews:</b>\n"
            "Members tap ⭐ Leave a review under a drop, pick 1 to 5 stars and send a message. "
            "It is posted to the review channel and a ⭐ card shows up here. "
            "Use 🗑 Remove on the card to take it down. Reply to the card to message the user.\n\n"
            "<b>Support:</b>\n"
            "/contact messages show up here as a 🆘 card and tag the admins. "
            "Reply to the card and the bot passes your answer to the user. "
            "Tap Resolved when done, the user is told. Tap Close to dismiss a ticket "
            "without telling the user.\n\n"
            "<b>Drop requests:</b>\n"
            "/ask requests (members only, 3 per day) show up as a 🎁 card with "
            "Dropped, Can't get it, Denied and Ignore buttons. The user is told the "
            "result, except on Ignore. After you pick one, the card asks if you want to "
            "add a note: one included in the user's message, an internal one only "
            "admins see, or skip. The user gets their message once you choose, or after "
            "3 minutes. /requests lists the open ones.\n\n"
            "<b>Bans:</b>\n"
            "<code>/ban @username reason</code> bans from the bot and the private channel. "
            "They get a ban message with an Appeal button, and the appeal shows up here "
            "with Unban and Reject. <code>/unban @username</code> lifts it.\n\n"
            "<b>DM a user:</b>\n"
            "<code>/say @username your text</code> or <code>/say 12345 your text</code>. "
            "They must have started the bot.\n\n"
            "<b>Private required channels:</b>\n"
            "<code>/addrequired -100xxx https://t.me/+xxxx</code>\n\n"
            "Full command list: /help"
        )

    await q.edit_message_text(
        body,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="panel_home")]]),
    )


async def panel_home(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    await q.answer()
    await q.edit_message_text(
        "<b>Admin Panel</b>",
        reply_markup=panel_markup(),
        parse_mode=ParseMode.HTML,
    )


# /stats, /whois, /pardon

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    now = int(time.time())
    today = now - now % 86400
    with db() as c:
        def q(sql, *a):
            return c.execute(sql, a).fetchone()[0]
        tk = q("SELECT COUNT(*) FROM contact_threads WHERE kind IN ('support','reply') "
               "AND closed=0 AND admin_msg_id=ticket")
        body = (
            f"Known users: <b>{q('SELECT COUNT(*) FROM users')}</b>\n"
            f"Started bot: <b>{q('SELECT COUNT(*) FROM users WHERE started_at IS NOT NULL')}</b>\n"
            f"In private now: <b>{q('SELECT COUNT(*) FROM users WHERE in_private=1')}</b>\n"
            f"Joined today: <b>{q('SELECT COUNT(*) FROM users WHERE joined_private_at>=?', today)}</b>\n"
            f"Active 24h: <b>{q('SELECT COUNT(*) FROM users WHERE last_seen>=?', now - 86400)}</b>\n"
            f"Blocked bot: <b>{q('SELECT COUNT(*) FROM users WHERE blocked_at IS NOT NULL')}</b>\n"
            f"Flagged (strikes): <b>{q('SELECT COUNT(*) FROM users WHERE strikes>0')}</b>\n"
            f"Banned: <b>{q('SELECT COUNT(*) FROM users WHERE banned_at IS NOT NULL')}</b>\n"
            f"Open requests: <b>{q('SELECT COUNT(*) FROM requests WHERE status=?', 'open')}</b>\n"
            f"Open tickets: <b>{tk}</b>\n"
            f"Reviews: <b>{q('SELECT COUNT(*) FROM reviews')}</b>"
            f" (avg {q('SELECT COALESCE(ROUND(AVG(rating),1),0) FROM reviews')}⭐)"
        )
    await update.effective_message.reply_text(body, parse_mode=ParseMode.HTML)


async def whois(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /whois <user_id or @username>")
        return
    arg = context.args[0]
    with db() as c:
        if arg.lstrip("-").isdigit():
            u = c.execute("SELECT * FROM users WHERE user_id=?", (int(arg),)).fetchone()
        else:
            u = c.execute("SELECT * FROM users WHERE LOWER(username)=?",
                          (arg.lstrip("@").lower(),)).fetchone()
        if not u:
            await update.effective_message.reply_text("User not found.")
            return
        j = c.execute("SELECT invite_link FROM joins WHERE user_id=?", (u["user_id"],)).fetchone()
        evs = c.execute("SELECT event,created_at FROM events WHERE user_id=? "
                        "ORDER BY id DESC LIMIT 5", (u["user_id"],)).fetchall()
    name = escape(f"{u['first_name'] or ''} {u['last_name'] or ''}".strip() or "-")
    text = (
        f"<b>{name}</b> {label(u['user_id'], True)}\n"
        f"Lang: {escape(u['language'] or '-')} · Premium: {'yes' if u['is_premium'] else 'no'}\n"
        f"First seen: {ft(u['first_seen'])}\n"
        f"Last seen: {ft(u['last_seen'])}\n"
        f"Started bot: {ft(u['started_at'])}\n"
        f"Messages seen: {u['msg_count'] or 0}\n"
        f"In private: {'yes' if u['in_private'] else 'no'}\n"
        f"Joined private: {ft(u['joined_private_at'])}\n"
        f"Invite used: <code>{escape(j['invite_link']) if j and j['invite_link'] else '-'}</code>\n"
        f"Left/kicked: {ft(u['left_private_at'])} ({escape(u['kick_reason'] or '-')})\n"
        f"Strikes: {u['strikes'] or 0} · Blocked bot: {'yes' if u['blocked_at'] else 'no'}\n"
        f"Banned: {ft(u['banned_at'])} ({escape(u['ban_reason'] or '-')})\n\n"
        "<b>Recent:</b>\n"
        + ("\n".join(f"{ft(e['created_at'])} · {escape(e['event'])}" for e in evs) or "-")
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def pardon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context, owner=True):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /pardon <user_id>")
        return
    uid = int(context.args[0])
    with db() as c:
        c.execute("UPDATE users SET strikes=0 WHERE user_id=?", (uid,))
    event(update.effective_user.id, "pardoned", label(uid))
    await update.effective_message.reply_text(
        f"Strikes cleared for {label(uid, True)}", parse_mode=ParseMode.HTML)


# /broadcast, /reminder, /say

def started_user_ids():
    with db() as c:
        return [r["user_id"] for r in c.execute(
            "SELECT user_id FROM users WHERE started_at IS NOT NULL AND blocked_at IS NULL "
            "AND banned_at IS NULL"
        ).fetchall()]


async def send_to_users(context, ids, send_one, what):
    """Runs send_one(uid) for every id. Returns (sent, failed)."""
    sent = failed = 0
    for uid in ids:
        try:
            try:
                await send_one(uid)
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                await send_one(uid)
            sent += 1
        except Forbidden:
            failed += 1
            with db() as c:
                c.execute("UPDATE users SET blocked_at=? WHERE user_id=?",
                          (int(time.time()), uid))
        except TelegramError as e:
            failed += 1
            log.warning("%s to %s failed: %s", what, label(uid), e)
        await asyncio.sleep(0.05)
    return sent, failed


def confirm_markup(token):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Send", callback_data=f"send:{token}:go"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"send:{token}:no"),
    ]])


def new_pending_send(context, job):
    """Keeps a broadcast/reminder waiting for the admin's confirmation. Returns its token."""
    store = context.bot_data.setdefault("pending_sends", {})
    now = time.time()
    for k in [k for k, v in store.items() if now - v["time"] > 600]:
        store.pop(k)
    seq = context.bot_data["send_seq"] = context.bot_data.get("send_seq", 0) + 1
    job["time"] = now
    store[str(seq)] = job
    return str(seq)


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    src = msg.reply_to_message
    parts = (msg.text or "").split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ""

    if not src and not text:
        await msg.reply_text(
            "Reply to a message with /broadcast, or send <code>/broadcast your text</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    n = len(started_user_ids())
    if not n:
        await msg.reply_text("There's nobody to send to yet.")
        return
    token = new_pending_send(context, {
        "kind": "broadcast", "text": text,
        "src_chat": src.chat_id if src else None,
        "src_msg": src.message_id if src else None})
    what = (f"“{escape(text[:300])}”" if text
            else "the message you replied to")
    await msg.reply_text(
        f"📣 Send {what} to <b>{n}</b> users?",
        parse_mode=ParseMode.HTML, reply_markup=confirm_markup(token))


async def reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tells everyone about the Request a drop, Support and Review buttons."""
    if not await admin_guard(update, context):
        return
    n = len(started_user_ids())
    if not n:
        await update.effective_message.reply_text("There's nobody to send to yet.")
        return
    token = new_pending_send(context, {"kind": "reminder"})
    await update.effective_message.reply_text(
        f"🔔 Send the reminder (“Need anything? Pick one below.” with the buttons) "
        f"to <b>{n}</b> users?",
        parse_mode=ParseMode.HTML, reply_markup=confirm_markup(token))


async def send_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    _, token, action = q.data.split(":")
    job = context.bot_data.get("pending_sends", {}).pop(token, None)
    if not job or time.time() - job["time"] > 600:
        await q.answer("Already sent, cancelled or expired. Run the command again.",
                       show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return
    await q.answer()
    if action == "no":
        await q.edit_message_text("Cancelled. Nothing was sent.")
        return
    ids = started_user_ids()
    await q.edit_message_text(f"Sending to {len(ids)} users...")

    if job["kind"] == "reminder":
        what, title = "Reminder", "Reminder"

        async def send_one(uid):
            await context.bot.send_message(
                chat_id=uid, text="Need anything? Pick one below.", reply_markup=menu_markup())
    else:
        what, title = "Broadcast", "Broadcast"

        async def send_one(uid):
            if job["src_msg"]:
                await context.bot.copy_message(
                    chat_id=uid, from_chat_id=job["src_chat"], message_id=job["src_msg"],
                    reply_markup=menu_markup())
            else:
                await context.bot.send_message(
                    chat_id=uid, text=job["text"], reply_markup=menu_markup())

    sent, failed = await send_to_users(context, ids, send_one, what)
    event(q.from_user.id, job["kind"], f"sent={sent} failed={failed}")
    try:
        await q.edit_message_text(f"{title} done.\nSent: {sent}\nFailed: {failed}")
    except TelegramError:
        await q.message.reply_text(f"{title} done.\nSent: {sent}\nFailed: {failed}")


# /backup

def make_backup_file():
    """A consistent copy of the database, safe to take while the bot is running."""
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp.close()
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(tmp.name)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return tmp.name


async def send_backup(bot, to_id, caption):
    path = await asyncio.to_thread(make_backup_file)
    try:
        if os.path.getsize(path) > 49 * 1024 * 1024:
            raise ValueError("The database is over Telegram's 50 MB file limit.")
        name = datetime.now(timezone.utc).strftime("drops-backup-%Y%m%d-%H%M.sqlite3")
        with open(path, "rb") as f:
            await bot.send_document(to_id, f, filename=name, caption=caption)
    finally:
        os.remove(path)


async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only. The file goes to the owner's private chat with the bot, never the group."""
    if not await admin_guard(update, context, owner=True, group=False):
        return
    msg = update.effective_message
    try:
        await send_backup(context.bot, OWNER_ID, f"Backup {fmt_time(int(time.time()))}")
    except Forbidden:
        await msg.reply_text("I can't message you privately yet. Open a chat with me, "
                             "send /start, then run /backup again.")
        return
    except Exception as e:
        log.exception("Backup failed")
        await msg.reply_text(f"Backup failed: {escape(str(e))}")
        return
    event(update.effective_user.id, "backup")
    if update.effective_chat.type != "private":
        await msg.reply_text("✅ Backup sent to your private chat with the bot.")


async def backup_loop(app):
    """Optional automatic backups, set BACKUP_HOURS in .env (for example 24)."""
    while True:
        await asyncio.sleep(BACKUP_HOURS * 3600)
        try:
            await send_backup(app.bot, OWNER_ID, "Automatic backup")
        except Exception:
            log.exception("Automatic backup failed")


def resolve_user(arg):
    """'12345' or '@name' -> user id, or None if unknown."""
    arg = (arg or "").strip()
    if arg.lstrip("-").isdigit():
        return int(arg)
    with db() as c:
        r = c.execute("SELECT user_id FROM users WHERE LOWER(username)=?",
                      (arg.lstrip("@").lower(),)).fetchone()
    return r["user_id"] if r else None


async def say_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/say <id or @username> <text>, or reply to a message with /say <id or @username>."""
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    src = msg.reply_to_message
    parts = (msg.text or "").split(None, 2)
    text = parts[2].strip() if len(parts) > 2 else ""
    if len(parts) < 2 or (not text and not src):
        await msg.reply_text(
            "Usage:\n"
            "<code>/say @username your text</code>\n"
            "<code>/say 12345 your text</code>\n"
            "Or reply to a message (photo, file, anything) with <code>/say @username</code>.",
            parse_mode=ParseMode.HTML)
        return
    uid = resolve_user(parts[1])
    if not uid:
        await msg.reply_text(
            "I don't know that username. Use their numeric id instead. "
            "I only know people who have messaged the bot or been in a channel it manages.")
        return
    try:
        if src and text:
            await context.bot.send_message(uid, text)
            await context.bot.copy_message(
                chat_id=uid, from_chat_id=src.chat_id, message_id=src.message_id,
                reply_markup=say_reply_markup(update.effective_user.id))
        elif src:
            await context.bot.copy_message(
                chat_id=uid, from_chat_id=src.chat_id, message_id=src.message_id,
                reply_markup=say_reply_markup(update.effective_user.id))
        else:
            await context.bot.send_message(
                uid, text, reply_markup=say_reply_markup(update.effective_user.id))
    except Forbidden:
        await msg.reply_text(
            f"Couldn't deliver. {label(uid, True)} hasn't started the bot or has blocked it.",
            parse_mode=ParseMode.HTML)
        return
    except TelegramError as e:
        await msg.reply_text(
            f"Couldn't deliver to {label(uid, True)}: {escape(str(e))}",
            parse_mode=ParseMode.HTML)
        return
    with db() as c:
        c.execute("UPDATE users SET reply_ok=1 WHERE user_id=?", (uid,))
    event(update.effective_user.id, "say", f"to {label(uid)}: {text[:60] or 'media'}")
    await msg.reply_text(f"✅ Sent to {label(uid, True)}", parse_mode=ParseMode.HTML)


# /drop with public previews

BLOCK = "█"
PREVIEW_FOOTER = "🔒 Full drop is in the private channel."
FILE_FOOTER = "🔒 Full file is in the private channel."

KIND_LABELS = {
    "photo":      ("🖼", "photo drop"),
    "video":      ("🎬", "video drop"),
    "gif":        ("🎞", "GIF drop"),
    "audio":      ("🎵", "audio drop"),
    "voice":      ("🎙", "voice drop"),
    "video_note": ("⭕", "video message drop"),
    "sticker":    ("🏷", "sticker drop"),
    "poll":       ("📊", "poll drop"),
    "other":      ("🔥", "drop"),
}


def drop_kind(m):
    if m.text:
        return "text"
    if m.photo:
        return "photo"
    if m.animation:      # animations also carry .document, so check first
        return "gif"
    if m.video:
        return "video"
    if m.document:
        return "document"
    if m.audio:
        return "audio"
    if m.voice:
        return "voice"
    if m.video_note:
        return "video_note"
    if m.sticker:
        return "sticker"
    if m.poll:
        return "poll"
    return "other"


def parse_drop_args(text):
    """'/drop [hide] [teaser...]' -> (teaser, hide)"""
    parts = (text or "").split(None, 1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    hide = False
    pieces = arg.split(None, 1)
    if pieces and pieces[0].lower() == "hide":
        hide = True
        arg = pieces[1].strip() if len(pieces) > 1 else ""
    return arg, hide


def _sensitive(word):
    w = word.lower()
    return w.startswith("@") or "http" in w or "t.me" in w or "www." in w


def redact(text, limit=160):
    """Show the first few words, black out the rest, keeping word lengths."""
    words = (text or "").split()
    if not words:
        return ""
    show = min(3, max(1, len(words) // 3))
    out = [BLOCK * min(len(w), 12) if _sensitive(w) else escape(w) for w in words[:show]]
    used = len(" ".join(words[:show]))
    for w in words[show:]:
        piece = BLOCK * min(len(w), 12)
        used += len(piece) + 1
        if used > limit:
            out.append("…")
            break
        out.append(piece)
    return " ".join(out)


def snippet_for(teaser, original):
    if teaser:
        return escape(teaser[:300])
    return redact(original) if original else ""


def build_card(icon, title, meta="", snippet="", footer=PREVIEW_FOOTER):
    lines = [f"{icon} <b>{title}</b>"]
    if meta:
        lines.append(meta)
    if snippet:
        lines += ["", snippet]
    lines += ["", footer]
    return "\n".join(lines)


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def file_icon(ext, mime):
    if ext in {".zip", ".rar", ".7z", ".tar", ".gz"}:
        return "🗜"
    if ext in {".pdf", ".doc", ".docx", ".txt", ".xls", ".xlsx", ".ppt", ".pptx", ".csv"}:
        return "📄"
    if mime.startswith("audio/"):
        return "🎵"
    if mime.startswith("video/"):
        return "🎬"
    if mime.startswith("image/"):
        return "🖼"
    return "📎"


def blur_image(data):
    """Pixelate then blur so nothing is readable. Runs in a worker thread."""
    resample = getattr(Image, "Resampling", Image).BILINEAR
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((1280, 1280))
    w, h = img.size
    small = img.resize((max(1, w // 24), max(1, h // 24)), resample)
    img = small.resize((w, h), resample).filter(ImageFilter.GaussianBlur(10))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=70)
    return out.getvalue()


def preview_markup(bot):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Join Private Channel", url=bot_link(bot))]])


def review_button_markup(bot, drop_id):
    """The button under every drop in the private channel."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        "⭐ Leave a review",
        url=f"https://t.me/{bot.username}?start=rev_{drop_id}")]])


async def send_preview(context, src, teaser, hide, requested=False):
    """Posts the public preview and returns the sent message."""
    bot = context.bot
    kind = drop_kind(src)
    original = src.text or src.caption or ""
    snippet = snippet_for(teaser, original)
    markup = preview_markup(bot)
    new = "Requested" if requested else "New"

    async def send_card(text):
        return await bot.send_message(
            PUBLIC_CHAT, text, parse_mode=ParseMode.HTML, reply_markup=markup)

    # Photos and image files get a blurred picture
    file_id = None
    if kind == "photo":
        file_id = src.photo[-1].file_id
    elif (kind == "document"
          and (src.document.mime_type or "").startswith("image/")
          and (src.document.file_size or 0) <= MAX_BLUR_BYTES):
        file_id = src.document.file_id

    if file_id and HAVE_PIL:
        try:
            tg_file = await bot.get_file(file_id)
            data = bytes(await tg_file.download_as_bytearray())
            blurred = await asyncio.to_thread(blur_image, data)
            caption = build_card("🖼", f"{new} photo drop", snippet=snippet)
            return await bot.send_photo(
                PUBLIC_CHAT, blurred, caption=caption,
                parse_mode=ParseMode.HTML, reply_markup=markup)
        except Exception:
            log.exception("Blur failed, falling back to a locked card")

    if kind == "text":
        return await send_card(build_card("📝", f"{new} drop", snippet=snippet))

    if kind == "document":
        d = src.document
        name = d.file_name or "file"
        ext = os.path.splitext(name)[1].lower()
        icon = file_icon(ext, d.mime_type or "")
        size = human_size(d.file_size)
        if hide:
            title, meta = f"{new} drop: Document", size
        else:
            type_label = ext[1:].upper() or (d.mime_type or "file").split("/")[-1].upper()
            title = f"{new} drop: {escape(name[:60])}"
            meta = f"{size} · {escape(type_label)}"
        return await send_card(build_card(icon, title, meta, snippet, FILE_FOOTER))

    icon, label_text = KIND_LABELS.get(kind, KIND_LABELS["other"])
    return await send_card(build_card(icon, f"{new} {label_text}", snippet=snippet))


def item_from_message(msg):
    """Small description of one file/photo/video, used for album previews."""
    d = msg.document or msg.audio or msg.video or msg.animation
    if msg.photo:
        size, mime, name = (msg.photo[-1].file_size or 0), "image/jpeg", ""
    elif d:
        size = getattr(d, "file_size", 0) or 0
        mime = getattr(d, "mime_type", "") or ""
        name = getattr(d, "file_name", "") or getattr(d, "title", "") or ""
    else:
        size, mime, name = 0, "", ""
    return {"msg_id": msg.message_id, "kind": drop_kind(msg), "name": name,
            "size": size, "mime": mime, "caption": msg.caption or ""}


async def album_collect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remembers every message of an album sent in the admin group, so /drop can take them all."""
    msg, u = update.effective_message, update.effective_user
    if not msg or not msg.media_group_id or not u or not is_admin(u.id):
        return
    it = item_from_message(msg)
    now = int(time.time())
    with db() as c:
        c.execute(
            "INSERT OR REPLACE INTO album_items"
            "(media_group_id,msg_id,kind,name,size,mime,caption,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(msg.media_group_id), it["msg_id"], it["kind"], it["name"], it["size"],
             it["mime"], it["caption"], now))
        c.execute("DELETE FROM album_items WHERE created_at<?", (now - 86400,))


def album_preview_text(items, teaser, hide, requested):
    new = "Requested" if requested else "New"
    lines = []
    for n, i in enumerate(items, 1):
        size = human_size(i["size"])
        if i["kind"] == "document":
            name = i["name"] or "file"
            icon = file_icon(os.path.splitext(name)[1].lower(), i["mime"] or "")
            shown = "Document" if hide else escape(name[:60])
        else:
            icon, lab = KIND_LABELS.get(i["kind"], KIND_LABELS["other"])
            shown = lab.replace(" drop", "")
            shown = shown[:1].upper() + shown[1:]
            if i["kind"] == "audio" and i["name"] and not hide:
                shown = escape(i["name"][:60])
        lines.append(f"{n}. {icon} {shown} · {size}")
    all_docs = all(i["kind"] == "document" for i in items)
    caption = next((i["caption"] for i in items if i.get("caption")), "")
    return build_card(
        "📦", f"{new} drop: {len(items)} {'files' if all_docs else 'items'}",
        "\n" + "\n".join(lines), snippet_for(teaser, caption),
        "🔒 Full files are in the private channel." if all_docs else PREVIEW_FOOTER)


async def drop_album(update, context, source, items, teaser, hide, requested):
    msg = update.effective_message
    ids = [i["msg_id"] for i in items]
    with db() as c:
        did = c.execute("INSERT INTO drops(kind,requested,created_at) VALUES(?,?,?)",
                        ("album", int(requested), int(time.time()))).lastrowid
    try:
        try:
            copied = await context.bot.copy_messages(
                chat_id=PRIVATE_CHAT, from_chat_id=source.chat_id, message_ids=ids)
        except AttributeError:   # older python-telegram-bot: copy one by one
            copied = [await context.bot.copy_message(PRIVATE_CHAT, source.chat_id, mid)
                      for mid in ids]
    except TelegramError as e:
        with db() as c:
            c.execute("DELETE FROM drops WHERE id=?", (did,))
        log.exception("Album drop failed (private copy)")
        await msg.reply_text(f"Failed to post in the private channel: {escape(str(e))}")
        return
    first_id = copied[0].message_id
    try:   # albums can't carry buttons, so the review button gets its own line under them
        await context.bot.send_message(
            PRIVATE_CHAT, "⭐ Rate this drop",
            reply_markup=review_button_markup(context.bot, did))
    except TelegramError:
        log.exception("Review button message failed")
    with db() as c:
        c.execute("UPDATE drops SET private_msg_id=? WHERE id=?", (first_id, did))

    try:
        preview = await context.bot.send_message(
            PUBLIC_CHAT, album_preview_text(items, teaser, hide, requested),
            parse_mode=ParseMode.HTML, reply_markup=preview_markup(context.bot))
    except TelegramError as e:
        log.exception("Album preview failed")
        event(update.effective_user.id, "drop_published",
              f"drop=#{did}; album of {len(ids)}; private={first_id}; preview FAILED")
        await msg.reply_text(
            "Posted in the private channel, but the public preview failed: "
            f"{escape(str(e))}")
        return
    event(update.effective_user.id, "drop_published",
          f"drop=#{did}; album of {len(ids)}; private={first_id}; public={preview.message_id}"
          + ("; requested" if requested else ""))
    note = "requested preview" if requested else "preview"
    done = await msg.reply_text(
        f"Done. Full drop ({len(ids)} files) is in private, {note} is up in public.")
    now = int(time.time())
    with db() as c:
        c.executemany(
            "INSERT OR REPLACE INTO drop_previews(admin_msg_id,preview_id,created_at) "
            "VALUES(?,?,?)",
            [(done.message_id, preview.message_id, now)]
            + [(i, preview.message_id, now) for i in ids])


async def drop(update: Update, context: ContextTypes.DEFAULT_TYPE, requested=False):
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    source = msg.reply_to_message
    if not source:
        await msg.reply_text(
            "Reply to the message you want to drop, then send /drop "
            "(or /dropr if it was requested).\n"
            "Optional: /drop your teaser, or /drop hide for files."
        )
        return

    teaser, hide = parse_drop_args(msg.text)

    # Several files sent together (an album): drop them all in one go
    if source.media_group_id:
        with db() as c:
            rows = c.execute(
                "SELECT msg_id,kind,name,size,mime,caption FROM album_items "
                "WHERE media_group_id=? ORDER BY msg_id",
                (str(source.media_group_id),)).fetchall()
        items = [dict(r) for r in rows]
        if not any(i["msg_id"] == source.message_id for i in items):
            items.append(item_from_message(source))
            items.sort(key=lambda i: i["msg_id"])
        if len(items) > 1:
            await drop_album(update, context, source, items, teaser, hide, requested)
            return

    # Register the drop first so its review button knows its id
    with db() as c:
        did = c.execute("INSERT INTO drops(kind,requested,created_at) VALUES(?,?,?)",
                        (drop_kind(source), int(requested), int(time.time()))).lastrowid

    try:
        private_copy = await context.bot.copy_message(
            chat_id=PRIVATE_CHAT,
            from_chat_id=source.chat_id,
            message_id=source.message_id,
            reply_markup=review_button_markup(context.bot, did),
        )
    except TelegramError as e:
        with db() as c:
            c.execute("DELETE FROM drops WHERE id=?", (did,))
        log.exception("Drop failed (private copy)")
        await msg.reply_text(f"Failed to post in the private channel: {escape(str(e))}")
        return
    with db() as c:
        c.execute("UPDATE drops SET private_msg_id=? WHERE id=?",
                  (private_copy.message_id, did))

    try:
        preview = await send_preview(context, source, teaser, hide, requested)
    except TelegramError as e:
        log.exception("Drop preview failed")
        event(update.effective_user.id, "drop_published",
              f"drop=#{did}; kind={drop_kind(source)}; private={private_copy.message_id}; "
              "preview FAILED")
        await msg.reply_text(
            "Posted in the private channel, but the public preview failed: "
            f"{escape(str(e))}")
        return

    event(
        update.effective_user.id, "drop_published",
        f"drop=#{did}; kind={drop_kind(source)}; private={private_copy.message_id}; "
        f"public={preview.message_id}" + ("; requested" if requested else "")
    )
    note = "requested preview" if requested else "preview"
    done = await msg.reply_text(f"Done. Full drop is in private, {note} is up in public.")
    now = int(time.time())
    with db() as c:
        c.executemany(
            "INSERT OR REPLACE INTO drop_previews(admin_msg_id,preview_id,created_at) "
            "VALUES(?,?,?)",
            [(done.message_id, preview.message_id, now),
             (source.message_id, preview.message_id, now)])


async def dropr(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Same as /drop, but the public preview says it was requested."""
    await drop(update, context, requested=True)


async def prv_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply to a drop's Done message with /prv to get its public preview here."""
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    ref = msg.reply_to_message
    row = None
    if ref:
        with db() as c:
            row = c.execute("SELECT preview_id FROM drop_previews WHERE admin_msg_id=?",
                            (ref.message_id,)).fetchone()
    if not row:
        await msg.reply_text(
            "Reply to a drop's Done message (or the message you dropped) with /prv.")
        return
    try:
        await context.bot.copy_message(
            chat_id=msg.chat_id, from_chat_id=PUBLIC_CHAT,
            message_id=row["preview_id"], reply_markup=preview_markup(context.bot))
    except TelegramError as e:
        await msg.reply_text(
            f"Couldn't copy the preview, it may have been deleted: {escape(str(e))}")


# Member tracking

async def my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mu = update.my_chat_member
    if mu and mu.chat.type == "private":
        user_id = mu.chat.id
        if mu.new_chat_member.status == ChatMemberStatus.BANNED:
            with db() as c:
                c.execute("UPDATE users SET blocked_at=? WHERE user_id=?", (int(time.time()), user_id))
            event(user_id, "blocked_bot")
        elif mu.new_chat_member.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
            with db() as c:
                c.execute("UPDATE users SET blocked_at=NULL WHERE user_id=?", (user_id,))


async def kick_from_private(bot, user_id):
    """Remove without a permanent ban so they can rejoin with a fresh link."""
    await bot.ban_chat_member(PRIVATE_CHAT, user_id)
    await bot.unban_chat_member(PRIVATE_CHAT, user_id, only_if_banned=True)


async def chat_member_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if not cm:
        return
    user = cm.new_chat_member.user
    upsert_user(user)
    was_in, now_in = is_in(cm.old_chat_member), is_in(cm.new_chat_member)
    now = int(time.time())

    # Private channel joins and leaves
    if cm.chat.id == PRIVATE_CHAT:
        if not was_in and now_in:
            await on_private_join(cm, user, context, now)
        elif was_in and not now_in:
            with db() as c:
                c.execute("UPDATE users SET in_private=0, left_private_at=? WHERE user_id=?",
                          (now, user.id))
            event(user.id, "left_private_channel")
        return

    # Required channel: kick on leave
    if was_in and not now_in:
        with db() as c:
            req = c.execute("SELECT title FROM required_channels WHERE chat_id=?",
                            (str(cm.chat.id),)).fetchone()
        if not req:
            return
        try:
            pm = await context.bot.get_chat_member(PRIVATE_CHAT, user.id)
        except TelegramError:
            return
        if pm.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
            return  # not in private, or admin/owner
        try:
            await kick_from_private(context.bot, user.id)
        except TelegramError as e:
            log.warning("Kick on leave failed for %s: %s", label_user(user), e)
            await admin_log(
                context.bot,
                "⚠️ Left a required channel but the kick from private failed\n"
                f"User: {label_user(user, True)}\n"
                f"Channel: {escape(req['title'])}\n"
                f"Error: {escape(str(e))}"
            )
            return
        with db() as c:
            c.execute("UPDATE users SET in_private=0, left_private_at=?, kick_reason=? "
                      "WHERE user_id=?", (now, f"left {req['title']}", user.id))
        event(user.id, "kicked_left_required", req["title"])
        dm_ok = True
        try:
            await context.bot.send_message(
                user.id,
                f"You left {req['title']}, so you've been removed from the private "
                "channel. Rejoin it and send /start to get a new link.")
        except TelegramError:
            dm_ok = False
        await admin_log(
            context.bot,
            "🚪 Left a required channel, kicked from private\n"
            f"User: {label_user(user, True)}\n"
            f"Channel: {escape(req['title'])}\n"
            f"DM: {'sent' if dm_ok else 'not delivered (user never started or blocked the bot)'}"
        )


async def on_private_join(cm, user, context, now):
    with db() as c:
        b = c.execute("SELECT banned_at FROM users WHERE user_id=?", (user.id,)).fetchone()
    if b and b["banned_at"]:
        try:
            await context.bot.ban_chat_member(PRIVATE_CHAT, user.id)
        except TelegramError:
            pass
        return
    link = cm.invite_link.invite_link if cm.invite_link else ""
    owner_id = None
    if link:
        with db() as c:
            r = c.execute("SELECT user_id FROM invites WHERE invite_link=?", (link,)).fetchone()
            owner_id = r["user_id"] if r else None

    # Anti-share: joined with a link that was generated for someone else
    if owner_id and owner_id != user.id and not is_admin(user.id):
        try:
            await kick_from_private(context.bot, user.id)
            await context.bot.revoke_chat_invite_link(PRIVATE_CHAT, link)
        except TelegramError as e:
            log.warning("Anti-share kick failed for %s: %s", label_user(user), e)
        with db() as c:
            c.execute("UPDATE invites SET revoked_at=? WHERE invite_link=?", (now, link))
            c.execute("UPDATE users SET strikes=COALESCE(strikes,0)+1 WHERE user_id=?",
                      (owner_id,))
            strikes = c.execute("SELECT strikes FROM users WHERE user_id=?",
                                (owner_id,)).fetchone()["strikes"]
        event(owner_id, "link_shared", f"used by {label_user(user)}")
        for uid, text in (
            (owner_id, "⚠️ Your invite link was used by someone else. "
                       + ("Access revoked." if strikes >= MAX_STRIKES
                          else f"Strike {strikes}/{MAX_STRIKES}. Don't share links.")),
            (user.id, "That invite link was made for someone else, so you were removed. "
                      "Send /start to the bot to get your own."),
        ):
            try:
                await context.bot.send_message(uid, text)
            except TelegramError:
                pass
        await admin_log(
            context.bot,
            "🚨 Invite link shared\n"
            f"Owner: {label(owner_id, True)}\n"
            f"Joiner: {label_user(user, True)}\n"
            f"Owner strikes: {strikes}/{MAX_STRIKES}"
        )
        return

    # Normal join
    with db() as c:
        c.execute("INSERT OR REPLACE INTO joins(user_id,chat_id,joined_at,invite_link) "
                  "VALUES(?,?,?,?)", (user.id, str(PRIVATE_CHAT), now, link))
        c.execute("UPDATE users SET in_private=1, joined_private_at=?, kick_reason=NULL "
                  "WHERE user_id=?", (now, user.id))
        if link:
            c.execute("UPDATE invites SET joined_at=? WHERE invite_link=?", (now, link))
    event(user.id, "joined_private_channel", link)
    try:
        await context.bot.send_message(
            user.id,
            "You're in. All drops will show up in the private channel from now on.\n\n"
            "Need anything? Pick one below.",
            reply_markup=menu_markup())
    except TelegramError:
        pass


# Buttons and shared settings for support, drop requests and reviews

CONTACT_LIMIT   = 5     # support messages per user ...
CONTACT_WINDOW  = 600   # ... per this many seconds
ASK_DAILY_LIMIT = 3     # drop requests per user per 24 hours
REQUEST_DM_DELAY = 180  # seconds before the user gets the plain outcome message if you pick no note option
REVIEW_DAILY_LIMIT = 5  # reviews per user per 24 hours (and only one per drop)
AWAIT_SECONDS   = 600   # how long the bot waits for a follow-up message
REQUEST_MAX_LEN = 500
REVIEW_MAX_LEN  = 600

REVOKED_TEXT = ("Your access has been revoked for sharing an invite link. "
                "Tap below to reach the admins.")


def menu_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🎁 Request a drop", callback_data="menu:ask"),
        InlineKeyboardButton("🆘 Support", callback_data="menu:support"),
    ], [
        InlineKeyboardButton("⭐ Review", callback_data="menu:review"),
    ]])


def say_reply_markup(admin_id):
    """Reply button under an admin's /say message. The reply goes back to that admin."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("💬 Reply", callback_data=f"sayr:{admin_id}")]])


def private_post_link(msg_id):
    """Link to a post in the private channel. Only opens for people who are members."""
    if isinstance(PRIVATE_CHAT, int):
        cid = str(PRIVATE_CHAT)
        return f"https://t.me/c/{cid[4:]}/{msg_id}" if cid.startswith("-100") else None
    return f"https://t.me/{str(PRIVATE_CHAT).lstrip('@')}/{msg_id}"


def latest_drop_link():
    with db() as c:
        r = c.execute("SELECT private_msg_id FROM drops WHERE private_msg_id IS NOT NULL "
                      "ORDER BY id DESC LIMIT 1").fetchone()
    return private_post_link(r["private_msg_id"]) if r else None


def member_markup(link=None):
    """The menu for people already in the private channel, with a jump to the newest drop."""
    rows = [list(r) for r in menu_markup().inline_keyboard]
    if link:
        rows.insert(0, [InlineKeyboardButton("🔥 Latest drop", url=link)])
    return InlineKeyboardMarkup(rows)


def support_button_markup():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🆘 Support", callback_data="menu:support")]])


def access_markup():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔑 Get access", callback_data="get_access")]])


def choice_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🎁 Request a drop", callback_data="pm:ask"),
        InlineKeyboardButton("🆘 Support", callback_data="pm:support"),
    ], [
        InlineKeyboardButton("⭐ Review", callback_data="pm:review"),
        InlineKeyboardButton("🔑 Get access", callback_data="get_access"),
    ]])


def request_markup(rid):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Dropped", callback_data=f"req:{rid}:done"),
            InlineKeyboardButton("❌ Can't get it", callback_data=f"req:{rid}:no"),
        ],
        [
            InlineKeyboardButton("🚫 Denied", callback_data=f"req:{rid}:den"),
            InlineKeyboardButton("🙈 Ignore", callback_data=f"req:{rid}:ign"),
        ],
    ])


def reply_to(msg):
    async def _reply(text, markup=None):
        await msg.reply_text(text, reply_markup=markup)
    return _reply


def edit_to(q):
    async def _reply(text, markup=None):
        await q.edit_message_text(text, reply_markup=markup)
    return _reply


def contact_allowed(context, uid):
    now = time.time()
    times = context.bot_data.setdefault("contact_times", {}).setdefault(uid, [])
    times[:] = [t for t in times if now - t < CONTACT_WINDOW]
    if len(times) >= CONTACT_LIMIT:
        return False
    times.append(now)
    return True


def admin_ids():
    ids = [OWNER_ID] if OWNER_ID else []
    with db() as c:
        ids += [r["user_id"] for r in c.execute("SELECT user_id FROM admins")]
    return list(dict.fromkeys(ids))


def mention_admin(uid):
    """Tags one admin: @username when known, otherwise a name mention."""
    with db() as c:
        r = c.execute("SELECT username, first_name FROM users WHERE user_id=?",
                      (uid,)).fetchone()
    if r and r["username"]:
        return f"@{r['username']}"
    name = escape((r["first_name"] if r else "") or "admin")
    return f'<a href="tg://user?id={uid}">{name}</a>'


def admin_mentions():
    """Tags every admin."""
    return " ".join(mention_admin(uid) for uid in admin_ids())


def card_link(msg_id):
    cid = str(ADMIN_GROUP_ID)
    if msg_id and cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{msg_id}"
    return None


def request_card(rid, uid, text, footer="", note="", note_state=""):
    body = f"🎁 <b>Drop request #{rid}</b>\nFrom: {label(uid, True)}\n\n{escape(text)}"
    if footer:
        body += f"\n\n{footer}"
    if note:
        tag = {"user": "📨 Note sent to user", "internal": "🔒 Internal note"}.get(
            note_state, "📝 Note")
        body += f"\n\n{tag}: {escape(note)}"
    return body


def save_threads(ids, uid, kind="support", preview=""):
    """Remembers which admin-group messages belong to which user, so replies can be routed."""
    now = int(time.time())
    with db() as c:
        c.executemany(
            "INSERT OR REPLACE INTO contact_threads"
            "(admin_msg_id,user_id,created_at,kind,ticket,closed,preview) "
            "VALUES(?,?,?,?,?,0,?)",
            [(i, uid, now, kind, ids[0], preview[:120]) for i in ids])


# Support (/contact)

async def send_support(context, user, text=None, src_msg_id=None, ping=None):
    """Posts a support card to the admin group. Raises TelegramError on failure.
    ping: an admin id, set when the user answers that admin's /say message."""
    if ping:
        header = (f"💬 <b>Reply</b> from {label_user(user, True)}\n"
                  f"cc {mention_admin(ping)}")
    else:
        header = (f"🆘 <b>Support</b> from {label_user(user, True)}\n"
                  f"cc {admin_mentions()}")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Resolved", callback_data="sup:resolve"),
        InlineKeyboardButton("🔒 Close", callback_data="sup:close"),
    ]])
    ids = []
    if text:
        sent = await context.bot.send_message(
            ADMIN_GROUP_ID, f"{header}\n\n{escape(text[:3000])}",
            parse_mode=ParseMode.HTML, reply_markup=markup)
        ids.append(sent.message_id)
    else:
        head = await context.bot.send_message(
            ADMIN_GROUP_ID, header, parse_mode=ParseMode.HTML, reply_markup=markup)
        copy = await context.bot.copy_message(
            chat_id=ADMIN_GROUP_ID, from_chat_id=user.id, message_id=src_msg_id)
        ids += [head.message_id, copy.message_id]
    save_threads(ids, user.id, "reply" if ping else "support", text or "[media]")
    event(user.id, "support_message", (text or "media")[:60])


async def submit_support(context, user, reply, text=None, src_msg_id=None, ping=None):
    if not ADMIN_GROUP_ID:
        await reply("Support isn't set up right now.")
        return
    if not contact_allowed(context, user.id):
        await reply("You're sending messages too fast. Try again in a few minutes.")
        return
    try:
        await send_support(context, user, text=text, src_msg_id=src_msg_id, ping=ping)
    except TelegramError:
        log.exception("Support relay failed for %s", label_user(user))
        await reply("Couldn't reach the admins right now. Try again later.")
        return
    if ping:   # the user answered an admin's message
        await reply("✅ Your reply has been sent to the admins.\n"
                    "Their answer will show up right here in this chat.")
    else:
        await reply("✅ Message sent to the admins.\n"
                    "Their reply will show up right here in this chat.")


# Drop requests (/ask)

async def can_ask(context, user):
    """Returns (ok, message, markup)."""
    if is_admin(user.id):
        return True, "", None
    try:
        m = await context.bot.get_chat_member(PRIVATE_CHAT, user.id)
    except TelegramError:
        return False, "Couldn't check your membership right now. Try again in a bit.", None
    if not is_in(m):
        return (False,
                "Drop requests are for members of the private channel.",
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Get access", callback_data="get_access")]]))
    since = int(time.time()) - 86400
    with db() as c:
        n = c.execute("SELECT COUNT(*) FROM requests WHERE user_id=? AND created_at>=?",
                      (user.id, since)).fetchone()[0]
    if n >= ASK_DAILY_LIMIT:
        return False, f"You've used your {ASK_DAILY_LIMIT} requests for today. Try again later.", None
    return True, "", None


async def create_request(context, user, text):
    """Saves the request and posts its card. Returns the request id."""
    now = int(time.time())
    with db() as c:
        rid = c.execute("INSERT INTO requests(user_id,text,created_at) VALUES(?,?,?)",
                        (user.id, text, now)).lastrowid
    try:
        sent = await context.bot.send_message(
            ADMIN_GROUP_ID, request_card(rid, user.id, text),
            parse_mode=ParseMode.HTML, reply_markup=request_markup(rid))
    except TelegramError:
        with db() as c:
            c.execute("DELETE FROM requests WHERE id=?", (rid,))
        raise
    with db() as c:
        c.execute("UPDATE requests SET admin_msg_id=? WHERE id=?", (sent.message_id, rid))
    save_threads([sent.message_id], user.id, "request")
    event(user.id, "drop_request", f"#{rid} {text[:50]}")
    return rid


async def submit_request(context, user, text, reply):
    text = (text or "").strip()
    if not text:
        await reply("Please describe the drop you're looking for in text.")
        return
    if not ADMIN_GROUP_ID:
        await reply("Requests aren't set up right now.")
        return
    ok, why, markup = await can_ask(context, user)
    if not ok:
        await reply(why, markup)
        return
    try:
        rid = await create_request(context, user, text[:REQUEST_MAX_LEN])
    except TelegramError:
        log.exception("Request failed for %s", label_user(user))
        await reply("Couldn't send your request right now. Try again later.")
        return
    await reply("✅ Your drop request has been sent.\nWe'll notify you here when there's an update.")


# Reviews (button under every private drop)

def stars(n):
    return "⭐" * int(n)


def rating_markup(did):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"{n}⭐", callback_data=f"rv:{did}:{n}") for n in range(1, 6)
    ]])


def skip_markup():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Skip, rating only", callback_data="rvskip")]])


async def post_card(bot, chat, text, src=None, markup=None):
    """Sends a card. If src is a user's media message, it goes along with the card as caption."""
    if src is not None and (src.photo or src.video or src.document or src.animation):
        try:
            return await bot.copy_message(
                chat_id=chat, from_chat_id=src.chat_id, message_id=src.message_id,
                caption=text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except BadRequest:
            log.warning("Caption copy failed, sending the card as plain text")
    return await bot.send_message(
        chat, text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def review_gate(context, user, did):
    """Returns (ok, message, markup)."""
    with db() as c:
        d = c.execute("SELECT 1 FROM drops WHERE id=?", (did,)).fetchone() if did else True
        s = c.execute("SELECT strikes FROM users WHERE user_id=?", (user.id,)).fetchone()
        if did:
            dup = c.execute("SELECT 1 FROM reviews WHERE drop_id=? AND user_id=?",
                            (did, user.id)).fetchone()
        else:  # general review: one per 24 hours
            dup = c.execute("SELECT 1 FROM reviews WHERE drop_id=0 AND user_id=? "
                            "AND created_at>=?", (user.id, int(time.time()) - 86400)).fetchone()
    if not d:
        return False, "That drop can't be reviewed.", None
    with db() as c:
        today = c.execute("SELECT COUNT(*) FROM reviews WHERE user_id=? AND created_at>=?",
                          (user.id, int(time.time()) - 86400)).fetchone()[0]
    if today >= REVIEW_DAILY_LIMIT and not is_admin(user.id):
        return (False,
                f"You've reached the limit of {REVIEW_DAILY_LIMIT} reviews for today. "
                "Come back tomorrow.", None)
    if s and (s["strikes"] or 0) >= MAX_STRIKES and not is_admin(user.id):
        return False, REVOKED_TEXT, support_button_markup()
    if not is_admin(user.id):
        try:
            m = await context.bot.get_chat_member(PRIVATE_CHAT, user.id)
        except TelegramError:
            return False, "Couldn't check your membership right now. Try again in a bit.", None
        if not is_in(m):
            return False, "Reviews are for members of the private channel.", access_markup()
    if dup:
        return (False,
                "You've already reviewed this drop. Thanks!" if did
                else "You've already left a review today. Thanks!",
                None)
    return True, "", None


async def begin_review(update, context, did):
    user, msg = update.effective_user, update.effective_message
    with db() as c:
        c.execute("UPDATE users SET started_at=COALESCE(started_at,?), blocked_at=NULL "
                  "WHERE user_id=?", (int(time.time()), user.id))
    ok, why, markup = await review_gate(context, user, did)
    if not ok:
        await msg.reply_text(why, reply_markup=markup)
        return
    event(user.id, "review_started", f"drop #{did}")
    await msg.reply_text("How would you rate this drop?", reply_markup=rating_markup(did))


async def rating_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, did, n = q.data.split(":")
    did, n = int(did), int(n)
    ok, why, markup = await review_gate(context, q.from_user, did)
    if not ok:
        await q.answer()
        await q.edit_message_text(why, reply_markup=markup)
        return
    await q.answer()
    context.user_data["awaiting"] = ("review", time.time())
    context.user_data["review_ctx"] = {"drop_id": did, "rating": n}
    await q.edit_message_text(
        f"You rated it {stars(n)}\n\n"
        "Now send your review as a message: text, or a photo/video with a caption. "
        "Or skip the text.",
        reply_markup=skip_markup())


async def rvskip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx = context.user_data.pop("review_ctx", None)
    context.user_data.pop("awaiting", None)
    if not ctx:
        await q.edit_message_text("That review expired. Tap the review button again.")
        return
    await submit_review(context, q.from_user, edit_to(q),
                        ctx["drop_id"], ctx["rating"], "", None)


async def submit_review(context, user, reply, did, rating, text, src=None):
    ok, why, markup = await review_gate(context, user, did)
    if not ok:
        await reply(why, markup)
        return
    text = (text or "").strip()[:REVIEW_MAX_LEN]
    now = int(time.time())
    try:
        with db() as c:
            rid = c.execute(
                "INSERT INTO reviews(drop_id,user_id,rating,text,created_at) VALUES(?,?,?,?,?)",
                (did, user.id, rating, text, now)).lastrowid
            d = c.execute("SELECT kind, requested FROM drops WHERE id=?", (did,)).fetchone()
    except sqlite3.IntegrityError:
        await reply("You've already reviewed this drop. Thanks!")
        return

    # 1) the review channel: stars, their message (if any), who wrote it
    public = stars(rating)
    if text:
        public += f"\n\n{escape(text)}"
    public += f"\n\nReview from {label_user(user, True, link=False)}"
    posted, err = None, ""
    if REVIEW_CHAT:
        try:
            posted = await post_card(context.bot, REVIEW_CHAT, public, src)
            with db() as c:
                c.execute("UPDATE reviews SET channel_msg_id=? WHERE id=?",
                          (posted.message_id, rid))
        except TelegramError as e:
            err = str(e)
            log.exception("Review post failed")

    # 2) the admin group
    if ADMIN_GROUP_ID:
        kind = d["kind"] if d else "?"
        extra = ", requested" if d and d["requested"] else ""
        status = ("✅ Posted to the review channel" if posted
                  else f"⚠️ Not posted: {escape(err)}" if err
                  else "ℹ️ No review channel set (REVIEW_CHANNEL_ID in .env)")
        where = (f"Drop: #{did} ({escape(kind)}{extra})" if did else "Drop: general review")
        card = (f"⭐ <b>New review</b> (#{rid})\n"
                f"From: {label_user(user, True)}\n"
                f"{where}\n"
                f"Rating: {stars(rating)}")
        if text:
            card += f"\n\n{escape(text)}"
        card += f"\n\n{status}"
        remove = (InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑 Remove from channel", callback_data=f"rvdel:{rid}")]])
            if posted else None)
        try:
            sent = await post_card(context.bot, ADMIN_GROUP_ID, card, src, remove)
            with db() as c:
                c.execute("UPDATE reviews SET admin_msg_id=? WHERE id=?",
                          (sent.message_id, rid))
            save_threads([sent.message_id], user.id, "review")
        except TelegramError:
            log.exception("Review admin card failed")

    event(user.id, "review", f"#{rid} drop #{did} {rating}*")
    await reply(
        "Thanks for your review ⭐\n\n"
        + ("It's now live in the review channel." if posted
           else "The admins have received it."))


async def review_remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    rid = int(q.data.split(":")[1])
    with db() as c:
        row = c.execute("SELECT channel_msg_id FROM reviews WHERE id=?", (rid,)).fetchone()
    if not row or not row["channel_msg_id"] or not REVIEW_CHAT:
        await q.answer("Nothing to remove.", show_alert=True)
        return
    try:
        await context.bot.delete_message(REVIEW_CHAT, row["channel_msg_id"])
    except TelegramError as e:
        await q.answer(f"Couldn't remove it: {e}", show_alert=True)
        return
    with db() as c:
        c.execute("UPDATE reviews SET channel_msg_id=NULL WHERE id=?", (rid,))
    await q.answer("Removed from the review channel.")
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    await q.message.reply_text(
        f"🗑 Review #{rid} removed from the review channel by {label_user(q.from_user)}")
    event(q.from_user.id, "review_removed", f"#{rid}")


# User commands and plain messages

async def contact_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not user or not msg:
        return
    parts = (msg.text or "").split(None, 1)
    if len(parts) > 1 and parts[1].strip():
        await submit_support(context, user, reply_to(msg), text=parts[1].strip())
    else:
        context.user_data["awaiting"] = ("support", time.time())
        await msg.reply_text("Type your message and I'll send it to the admins.")


async def ask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not user or not msg:
        return
    parts = (msg.text or "").split(None, 1)
    if len(parts) > 1 and parts[1].strip():
        await submit_request(context, user, parts[1], reply_to(msg))
        return
    ok, why, markup = await can_ask(context, user)
    if not ok:
        await msg.reply_text(why, reply_markup=markup)
        return
    context.user_data["awaiting"] = ("ask", time.time())
    await msg.reply_text("What drop are you looking for? Send it as a message.")


async def private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u, msg = update.effective_user, update.effective_message
    if not u or not msg:
        return
    state = context.user_data.pop("awaiting", None)
    if state and time.time() - state[1] < AWAIT_SECONDS:
        if state[0] == "ask":
            await submit_request(context, u, msg.text or msg.caption or "", reply_to(msg))
        elif state[0] == "reply":
            if reply_closed(u.id):
                await msg.reply_text(CLOSED_FOR_USER)
            else:
                await submit_support(context, u, reply_to(msg), text=msg.text,
                                     src_msg_id=msg.message_id,
                                     ping=context.user_data.pop("reply_to", None))
        elif state[0] == "appeal":
            await submit_appeal(context, u, msg)
        elif state[0] == "review":
            ctx = context.user_data.pop("review_ctx", None)
            if not ctx:
                await msg.reply_text("That review expired. Tap the review button again.")
            elif not (msg.text or msg.photo or msg.video or msg.document or msg.animation):
                # not something a review can carry, keep waiting
                context.user_data["awaiting"] = state
                context.user_data["review_ctx"] = ctx
                await msg.reply_text(
                    "Please send text, or a photo/video with a caption.",
                    reply_markup=skip_markup())
            else:
                await submit_review(
                    context, u, reply_to(msg), ctx["drop_id"], ctx["rating"],
                    msg.text or msg.caption or "", None if msg.text else msg)
        else:
            await submit_support(context, u, reply_to(msg),
                                 text=msg.text, src_msg_id=msg.message_id)
        return

    # No command and nothing pending: ask where this should go
    context.user_data["pending"] = {
        "msg_id": msg.message_id, "text": msg.text, "caption": msg.caption,
        "time": time.time(),
    }
    await msg.reply_text("What's this about?", reply_markup=choice_markup())


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user = q.from_user
    if q.data == "menu:ask":
        ok, why, markup = await can_ask(context, user)
        if not ok:
            await q.message.reply_text(why, reply_markup=markup)
            return
        context.user_data["awaiting"] = ("ask", time.time())
        await q.message.reply_text("What drop are you looking for? Send it as a message.")
    elif q.data == "menu:review":
        ok, why, markup = await review_gate(context, user, 0)
        if not ok:
            await q.message.reply_text(why, reply_markup=markup)
            return
        await q.message.reply_text("How would you rate us?", reply_markup=rating_markup(0))
    else:
        context.user_data["awaiting"] = ("support", time.time())
        await q.message.reply_text("Type your message and I'll send it to the admins.")


async def pending_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    pend = context.user_data.pop("pending", None)
    if not pend or time.time() - pend["time"] > AWAIT_SECONDS:
        await q.answer()
        await q.edit_message_text("That message expired. Please send it again.")
        return
    await q.answer()
    reply = edit_to(q)
    if q.data == "pm:review":
        ok, why, markup = await review_gate(context, user, 0)
        if not ok:
            await q.edit_message_text(why, reply_markup=markup)
        else:
            await q.edit_message_text("How would you rate us?", reply_markup=rating_markup(0))
        return
    if q.data == "pm:ask":
        await submit_request(context, user, pend["text"] or pend["caption"] or "", reply)
    else:
        await submit_support(context, user, reply,
                             text=pend["text"], src_msg_id=pend["msg_id"])


CLOSED_FOR_USER = ("This conversation has been closed. "
                   "Send /contact to start a new support request.")


def reply_closed(uid):
    with db() as c:
        r = c.execute("SELECT reply_ok FROM users WHERE user_id=?", (uid,)).fetchone()
    return r is not None and r["reply_ok"] == 0


async def say_reply_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if reply_closed(q.from_user.id):
        await q.answer(CLOSED_FOR_USER, show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)   # drop the stale button
        except TelegramError:
            pass
        return
    await q.answer()
    context.user_data["awaiting"] = ("reply", time.time())
    context.user_data["reply_to"] = int(q.data.split(":")[1])
    await q.message.reply_text("Type your reply and I'll send it to the admins.")


async def get_access_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await access_flow(update, context)


# Admin side: request buttons, resolve button, /requests, replies

REQUEST_NAMES = {"done": "✅ Dropped", "declined": "❌ Couldn't get it",
                 "denied": "🚫 Denied", "ignored": "🙈 Ignored"}


def plain(html_text):
    return unescape(re.sub(r"<[^>]+>", "", html_text))


async def refresh_request_card(bot, row, q=None):
    """Makes the admin card match the request's saved state. Returns True if it was edited."""
    footer = row["footer_text"]
    if not footer and row["status"] in REQUEST_NAMES:
        who = label(row["handled_by"], True) if row["handled_by"] else "an admin"
        footer = f"{REQUEST_NAMES[row['status']]} by {who}"
    if row["status"] == "open":
        markup = request_markup(row["id"])
    elif not row["note_state"]:
        markup = note_prompt_markup(row["id"], row["status"] != "ignored")
    else:
        markup = None
    if row["dm_sent"] == 0 and row["status"] in ("done", "declined", "denied"):
        footer = (footer or "") + (
            "\n⏳ The user gets their message once you choose below, "
            f"or in {REQUEST_DM_DELAY // 60} minutes.")
    text = request_card(row["id"], row["user_id"], row["text"], footer or "",
                        row["note"] or "", row["note_state"] or "")

    async def edit(body, mode):
        if q is not None:
            await q.edit_message_text(body, parse_mode=mode, reply_markup=markup)
        else:
            await bot.edit_message_text(
                chat_id=ADMIN_GROUP_ID, message_id=row["admin_msg_id"],
                text=body, parse_mode=mode, reply_markup=markup)

    try:
        await edit(text, ParseMode.HTML)
        log.info("Edited request card #%s", row["id"])
        return True
    except TelegramError as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("Couldn't edit request card #%s (HTML): %s", row["id"], e)
        first_error = e
    try:  # same card as plain text, in case the formatting was the problem
        await edit(plain(text), None)
        return True
    except TelegramError as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("Couldn't edit request card #%s (plain): %s", row["id"], e)
        err = f"{first_error} / {e}"
    if q is not None:
        try:
            await q.message.reply_text(
                f"⚠️ Couldn't update the card for request #{row['id']}: {err}")
        except TelegramError:
            pass
    return False


def request_dm_text(row, note=""):
    """The user's outcome message (and its button) for a handled request."""
    base = {"done": "✅ Your requested drop is done. Check the private channel for the drop.",
            "declined": "❌ Sorry, we couldn't get this one right now.",
            "denied": "🚫 Sorry, this request was denied."}.get(row["status"])
    if not base:
        return None, None
    text = f"{base}\n\nRequest: {row['text'][:100]}"
    if note:
        text += f"\n\n📝 Note: {note}"
    if row["status"] == "done":        # done: only a review button
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⭐ Leave a review", callback_data="menu:review")]])
    elif row["status"] == "declined":  # couldn't get it: offer another request
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🎁 Request another drop", callback_data="menu:ask")]])
    else:                              # denied: they may want to ask why
        markup = support_button_markup()
    return text, markup


async def send_request_dm(bot, rid, note=""):
    """Sends the outcome message once. Returns 'sent', 'failed' or 'already'."""
    with db() as c:
        cur = c.execute("UPDATE requests SET dm_sent=1 WHERE id=? AND dm_sent=0", (rid,))
        row = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    if not row or cur.rowcount == 0:
        return "already"
    text, markup = request_dm_text(row, note)
    if not text:
        return "already"
    try:
        await bot.send_message(row["user_id"], text, reply_markup=markup)
        return "sent"
    except TelegramError as e:
        log.warning("Couldn't DM request #%s outcome: %s", rid, e)
        await admin_log(
            bot, f"⚠️ Couldn't message {label(row['user_id'], True)} about request "
                 f"#{rid}: {escape(str(e))}")
        return "failed"


async def auto_request_dm(bot, rid):
    """If nobody picks a note option, the user still gets their message."""
    await asyncio.sleep(REQUEST_DM_DELAY)
    await send_request_dm(bot, rid)


async def request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    _, rid, action = q.data.split(":")
    rid = int(rid)
    status = {"done": "done", "no": "declined", "den": "denied", "ign": "ignored"}[action]
    now = int(time.time())
    with db() as c:
        cur = c.execute(
            "UPDATE requests SET status=?, handled_by=?, handled_at=?, dm_sent=? "
            "WHERE id=? AND status='open'",
            (status, q.from_user.id, now, 1 if action == "ign" else 0, rid))
        row = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    if not row:
        await q.answer("Request not found.", show_alert=True)
        return
    if cur.rowcount == 0:
        who = label(row["handled_by"]) if row["handled_by"] else "someone"
        await q.answer(f"Already handled by {who}", show_alert=True)
        await refresh_request_card(context.bot, row, q)  # repairs a card that still shows buttons
        return
    await q.answer()
    with db() as c:
        c.execute("UPDATE contact_threads SET closed=1 WHERE admin_msg_id=?",
                  (row["admin_msg_id"],))

    names = {"done": "✅ Dropped", "no": "❌ Couldn't get it",
             "den": "🚫 Denied", "ign": "🙈 Ignored"}
    footer = f"{names[action]} by {label_user(q.from_user, True)}"
    if action != "ign":   # the user hears back after the note choice, or after a few minutes
        context.application.create_task(auto_request_dm(context.bot, rid))
    with db() as c:
        c.execute("UPDATE requests SET footer_text=? WHERE id=?", (footer, rid))
    with db() as c:
        fresh = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    await refresh_request_card(context.bot, fresh, q)
    event(q.from_user.id, f"request_{status}", f"#{rid} {label(row['user_id'])}")


async def support_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    await q.answer()
    footer = f"✅ Resolved by {label_user(q.from_user, True)}"

    # tell the user their request is closed
    with db() as c:
        r = c.execute("SELECT user_id, ticket FROM contact_threads WHERE admin_msg_id=?",
                      (q.message.message_id,)).fetchone()
        c.execute("UPDATE contact_threads SET closed=1 WHERE admin_msg_id=? OR ticket=?",
                  (q.message.message_id,
                   r["ticket"] if r and r["ticket"] else q.message.message_id))
        if r:   # the user can't answer old messages once the ticket is resolved
            c.execute("UPDATE users SET reply_ok=0 WHERE user_id=?", (r["user_id"],))
    if r:
        try:
            await context.bot.send_message(
                r["user_id"],
                "✅ Your support request has been marked as resolved.\n\n"
                "If you need anything else, send /contact any time.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🎁 Request a drop", callback_data="menu:ask"),
                    InlineKeyboardButton("⭐ Review", callback_data="menu:review"),
                ]]))
        except TelegramError:
            footer += "\n(couldn't DM the user)"

    base = getattr(q.message, "text_html", None)
    try:
        if base:
            await q.edit_message_text(f"{base}\n\n{footer}", parse_mode=ParseMode.HTML)
        else:
            await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError as e:
        log.warning("Couldn't mark support card resolved: %s", e)
    event(q.from_user.id, "support_resolved", label(r["user_id"]) if r else "")


def note_prompt_markup(rid, can_user=True):
    """After an outcome: a note for the user, an internal note, or skip."""
    first = []
    if can_user:
        first.append(InlineKeyboardButton("📨 Note to user", callback_data=f"nadd:{rid}:u"))
    first.append(InlineKeyboardButton("🔒 Internal note", callback_data=f"nadd:{rid}:i"))
    return InlineKeyboardMarkup(
        [first, [InlineKeyboardButton("⏭ Skip", callback_data=f"nskip:{rid}")]])


def pending_note(context, uid):
    wait = context.bot_data.get("note_wait", {}).get(uid)
    if wait and time.time() - wait["time"] <= AWAIT_SECONDS:
        return wait
    context.bot_data.get("note_wait", {}).pop(uid, None)
    return None


async def support_close_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Closes a ticket quietly: admins only, the user is not told anything."""
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    await q.answer()
    with db() as c:
        r = c.execute("SELECT user_id, ticket FROM contact_threads WHERE admin_msg_id=?",
                      (q.message.message_id,)).fetchone()
        c.execute("UPDATE contact_threads SET closed=1 WHERE admin_msg_id=? OR ticket=?",
                  (q.message.message_id,
                   r["ticket"] if r and r["ticket"] else q.message.message_id))
        if r:   # their old Reply button stops working too
            c.execute("UPDATE users SET reply_ok=0 WHERE user_id=?", (r["user_id"],))
    await append_footer(
        q, f"🔒 Closed by {label_user(q.from_user, True)} (the user was not notified)")
    event(q.from_user.id, "support_closed", label(r["user_id"]) if r else "")


async def nadd_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    _, rid, mode = q.data.split(":")
    rid, to_user = int(rid), mode == "u"
    with db() as c:
        row = c.execute("SELECT status FROM requests WHERE id=?", (rid,)).fetchone()
    if not row or row["status"] == "open":
        await q.answer("Handle the request first.", show_alert=True)
        return
    if to_user and row["status"] == "ignored":
        await q.answer("Ignored requests can't send the user a note.", show_alert=True)
        return
    await q.answer()
    if not to_user:   # internal note: the user's message goes out as it is
        await send_request_dm(context.bot, rid)
        with db() as c:
            fresh = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        await refresh_request_card(context.bot, fresh, q)
    context.bot_data.setdefault("note_wait", {})[q.from_user.id] = {
        "rid": rid, "time": time.time(), "to_user": to_user}
    await q.message.reply_text(
        f"📝 Reply to this message with the note for request #{rid}. "
        + ("It will be added to the user's message."
           if to_user else "Only admins will see it, it is never sent to the user."))


async def nskip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    rid = int(q.data.split(":")[1])
    with db() as c:
        c.execute("UPDATE requests SET note_state='skipped' WHERE id=? AND note_state IS NULL",
                  (rid,))
    await q.answer()
    await send_request_dm(context.bot, rid)
    with db() as c:
        fresh = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    await refresh_request_card(context.bot, fresh, q)


async def note_capture(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The admin's next text after tapping a note button becomes the note."""
    msg, u = update.effective_message, update.effective_user
    if not msg or not msg.text or not u or not is_admin(u.id):
        return
    wait = pending_note(context, u.id)
    if not wait:
        return
    context.bot_data["note_wait"].pop(u.id, None)
    rid, note, to_user = wait["rid"], msg.text.strip()[:500], wait["to_user"]
    with db() as c:
        c.execute("UPDATE requests SET note=?, note_state=? WHERE id=?",
                  (note, "user" if to_user else "internal", rid))
        row = c.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
    event(u.id, "request_note", f"#{rid} {'to user' if to_user else 'internal'} {note[:80]}")
    result = f"📝 Note saved for request #{rid}."
    if to_user and row:
        sent = await send_request_dm(context.bot, rid, note)
        if sent == "sent":
            result = f"📨 The user got their message with your note, request #{rid}."
        elif sent == "failed":
            result = (f"📝 Note saved for request #{rid}, but I couldn't message the user "
                      "(they may have blocked the bot).")
        else:   # their message already went out, so the note follows on its own
            try:
                await context.bot.send_message(
                    row["user_id"], f"📝 Note from the admins:\n\n{note}")
                result = (f"📨 Their message had already gone out, so the note was sent "
                          f"on its own for request #{rid}.")
            except TelegramError:
                result = (f"📝 Note saved for request #{rid}, but I couldn't message the "
                          "user (they may have blocked the bot).")
    if row and row["admin_msg_id"]:
        await refresh_request_card(context.bot, row)
    await msg.reply_text(result)


TICKETS_PER_PAGE = 10


def ago(ts):
    d = max(0, int(time.time()) - int(ts or 0))
    if d < 3600:
        return f"{max(1, d // 60)}m ago"
    if d < 86400:
        return f"{d // 3600}h ago"
    return f"{d // 86400}d ago"


def tickets_page(page):
    """Returns (text, markup) for one page of unresolved support tickets, newest first."""
    where = "kind IN ('support','reply') AND closed=0 AND admin_msg_id=ticket"
    with db() as c:
        total = c.execute(f"SELECT COUNT(*) FROM contact_threads WHERE {where}").fetchone()[0]
        pages = max(1, -(-total // TICKETS_PER_PAGE))
        page = min(max(page, 0), pages - 1)
        rows = c.execute(
            f"SELECT * FROM contact_threads WHERE {where} ORDER BY admin_msg_id DESC "
            "LIMIT ? OFFSET ?", (TICKETS_PER_PAGE, page * TICKETS_PER_PAGE)).fetchall()
    if not total:
        return "No open support tickets. 🎉", None
    lines = []
    for r in rows:
        link = card_link(r["admin_msg_id"])
        tail = f' (<a href="{link}">open</a>)' if link else ""
        icon = "💬" if r["kind"] == "reply" else "🆘"
        lines.append(f"{icon} {label(r['user_id'], True)} · {ago(r['created_at'])}: "
                     f"{escape((r['preview'] or '[media]')[:80])}{tail}")
    text = (f"<b>Open support tickets ({total})</b> · page {page + 1}/{pages}\n"
            "Tap open to jump to a ticket, then use Resolved or Close.\n\n"
            + "\n".join(lines))
    if pages == 1:
        return text, None
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"tkpg:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="tkpg:cur"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"tkpg:{page + 1}"))
    return text, InlineKeyboardMarkup([nav])


async def tickets_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    text, markup = tickets_page(0)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)


async def tickets_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    arg = q.data.split(":")[1]
    await q.answer()
    if not arg.isdigit():
        return
    text, markup = tickets_page(int(arg))
    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("Couldn't change tickets page: %s", e)


REQUESTS_PER_PAGE = 10


def requests_page(page):
    """Returns (text, markup) for one page of open requests, newest first."""
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM requests WHERE status='open'").fetchone()[0]
        pages = max(1, -(-total // REQUESTS_PER_PAGE))
        page = min(max(page, 0), pages - 1)
        rows = c.execute(
            "SELECT * FROM requests WHERE status='open' ORDER BY id DESC LIMIT ? OFFSET ?",
            (REQUESTS_PER_PAGE, page * REQUESTS_PER_PAGE)).fetchall()
    if not total:
        return "No open requests.", None
    lines = []
    for r in rows:
        link = card_link(r["admin_msg_id"])
        tail = f' (<a href="{link}">open</a>)' if link else ""
        lines.append(
            f"#{r['id']} {label(r['user_id'], True)}: {escape(r['text'][:80])}{tail}")
    text = (f"<b>Open requests ({total})</b> · page {page + 1}/{pages}\n\n"
            + "\n".join(lines))
    if pages == 1:
        return text, None
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"reqpg:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="reqpg:cur"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"reqpg:{page + 1}"))
    return text, InlineKeyboardMarkup([nav])


async def requests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    text, markup = requests_page(0)
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=markup,
        disable_web_page_preview=True)


async def requests_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    arg = q.data.split(":")[1]
    await q.answer()
    if not arg.isdigit():
        return   # the page counter button
    text, markup = requests_page(int(arg))
    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup,
            disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("Couldn't change requests page: %s", e)


CLOSED_TEXT = {
    "support": "⏳ This support ticket has expired. It was already closed, so you can't reply to it anymore.",
    "reply":   "⏳ This support ticket has expired. It was already closed, so you can't reply to it anymore.",
    "request": "⏳ This request has expired. It was already handled, so you can't reply to it anymore.",
    "appeal":  "⏳ This appeal has expired. It was already decided, so you can't reply to it anymore.",
}


async def admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    u = update.effective_user
    if not msg or not msg.reply_to_message or not u or not is_admin(u.id):
        return
    if msg.text and pending_note(context, u.id):
        return  # this reply is a note, note_capture handles it
    with db() as c:
        r = c.execute("SELECT user_id, kind, closed FROM contact_threads WHERE admin_msg_id=?",
                      (msg.reply_to_message.message_id,)).fetchone()
    if not r:
        return  # replying to something that isn't a support, request or review card
    if r["kind"] == "request":
        await msg.reply_text(
            "Replies aren't available on drop requests. Use the buttons on the card, "
            "or /say @username your text to message the user.")
        return
    if r["closed"]:
        await msg.reply_text(CLOSED_TEXT.get(r["kind"] or "support", CLOSED_TEXT["support"]))
        return
    uid = r["user_id"]
    try:
        if msg.text:
            await context.bot.send_message(
                uid, "💬 Reply from the admins:\n\n" + msg.text,
                reply_markup=say_reply_markup(u.id))
        else:
            await context.bot.send_message(uid, "💬 Reply from the admins:")
            await context.bot.copy_message(
                chat_id=uid, from_chat_id=msg.chat_id, message_id=msg.message_id,
                reply_markup=say_reply_markup(u.id))
        with db() as c:
            c.execute("UPDATE users SET reply_ok=1 WHERE user_id=?", (uid,))
        event(u.id, "contact_reply", label(uid))
        await msg.reply_text(f"✅ Sent to {label(uid, True)}", parse_mode=ParseMode.HTML)
    except Forbidden:
        with db() as c:
            c.execute("UPDATE users SET blocked_at=? WHERE user_id=?", (int(time.time()), uid))
        await msg.reply_text(
            f"Couldn't deliver, {label(uid, True)} blocked the bot.", parse_mode=ParseMode.HTML)
    except TelegramError as e:
        await msg.reply_text(
            f"Couldn't deliver to {label(uid, True)}: {escape(str(e))}", parse_mode=ParseMode.HTML)


# Bans and appeals

def appeal_markup():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📨 Appeal", callback_data="appeal")]])


def ban_text(reason):
    text = "🚫 You've been banned from this bot and the private channel."
    if reason:
        text += f"\n\nReason: {reason}"
    return text + "\n\nIf you think this is a mistake, tap Appeal below."


def ban_info(uid):
    with db() as c:
        r = c.execute("SELECT banned_at, ban_reason FROM users WHERE user_id=?",
                      (uid,)).fetchone()
    return r if r and r["banned_at"] else None


async def ban_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Banned users get the ban message with an Appeal button and nothing else."""
    u, chat = update.effective_user, update.effective_chat
    if not u or not chat or chat.type != "private" or is_admin(u.id):
        return
    q = update.callback_query
    if not q and not update.message:
        return
    info = ban_info(u.id)
    if not info:
        return
    if q and q.data == "appeal":
        return
    state = context.user_data.get("awaiting")
    if (update.message and state and state[0] == "appeal"
            and time.time() - state[1] < AWAIT_SECONDS
            and not (update.message.text or "").startswith("/")):
        return  # they are writing their appeal
    if q:
        await q.answer("You're banned. Use the Appeal button in the ban message.",
                       show_alert=True)
    else:
        await update.message.reply_text(
            ban_text(info["ban_reason"]), reply_markup=appeal_markup())
    raise ApplicationHandlerStop


async def do_ban(context, uid, reason):
    """Marks the user banned and bans them from the private channel. Returns an error text or ''."""
    now = int(time.time())
    with db() as c:
        c.execute(
            """INSERT INTO users(user_id,banned_at,ban_reason,in_private,left_private_at,kick_reason)
               VALUES(?,?,?,0,?,'banned')
               ON CONFLICT(user_id) DO UPDATE SET banned_at=excluded.banned_at,
               ban_reason=excluded.ban_reason, in_private=0,
               left_private_at=excluded.left_private_at, kick_reason='banned'""",
            (uid, now, reason, now))
    try:
        await context.bot.ban_chat_member(PRIVATE_CHAT, uid)
    except TelegramError as e:
        return str(e)
    return ""


async def do_unban(context, uid):
    """Lifts the ban everywhere. Returns an error text or ''."""
    with db() as c:
        c.execute("UPDATE users SET banned_at=NULL, ban_reason=NULL WHERE user_id=?", (uid,))
        c.execute("UPDATE appeals SET status='accepted' WHERE user_id=? AND status='open'",
                  (uid,))
    try:
        await context.bot.unban_chat_member(PRIVATE_CHAT, uid, only_if_banned=True)
    except TelegramError as e:
        return str(e)
    return ""


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ban <id or @username> [reason], or reply to a support/request/review card with /ban [reason]."""
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    parts = (msg.text or "").split(None, 2)
    ref_uid = None
    if msg.reply_to_message:
        with db() as c:
            r = c.execute("SELECT user_id FROM contact_threads WHERE admin_msg_id=?",
                          (msg.reply_to_message.message_id,)).fetchone()
        ref_uid = r["user_id"] if r else None
    first = parts[1] if len(parts) > 1 else ""
    if first and (first.lstrip("-").isdigit() or first.startswith("@")):
        uid = resolve_user(first)
        reason = parts[2].strip() if len(parts) > 2 else ""
        if not uid:
            await msg.reply_text(
                "I don't know that username. Use their numeric id instead.")
            return
    elif ref_uid:
        uid = ref_uid
        rest = (msg.text or "").split(None, 1)
        reason = rest[1].strip() if len(rest) > 1 else ""
    else:
        await msg.reply_text(
            "Usage:\n"
            "<code>/ban @username reason</code>\n"
            "<code>/ban 12345 reason</code>\n"
            "Or reply to a support, request or review card with <code>/ban reason</code>.",
            parse_mode=ParseMode.HTML)
        return
    if is_admin(uid):
        await msg.reply_text("You can't ban an admin.")
        return
    reason = reason[:300]
    err = await do_ban(context, uid, reason)
    dm_ok = True
    try:
        await context.bot.send_message(uid, ban_text(reason), reply_markup=appeal_markup())
    except TelegramError:
        dm_ok = False
    event(update.effective_user.id, "ban", f"{label(uid)} {reason[:80]}")
    await msg.reply_text(
        f"🚫 Banned {label(uid, True)}\n"
        f"Reason: {escape(reason or '-')}\n"
        "Bot: ✅\n"
        f"Private channel: {'✅' if not err else '⚠️ ' + escape(err)}\n"
        f"DM: {'sent' if dm_ok else 'not delivered'}",
        parse_mode=ParseMode.HTML)


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/unban <id or @username>"""
    if not await admin_guard(update, context):
        return
    msg = update.effective_message
    parts = (msg.text or "").split(None, 1)
    if len(parts) < 2:
        await msg.reply_text(
            "Usage: <code>/unban @username</code> or <code>/unban 12345</code>",
            parse_mode=ParseMode.HTML)
        return
    uid = resolve_user(parts[1].strip())
    if not uid:
        await msg.reply_text("I don't know that username. Use their numeric id instead.")
        return
    if not ban_info(uid):
        await msg.reply_text(f"{label(uid, True)} isn't banned.", parse_mode=ParseMode.HTML)
        return
    err = await do_unban(context, uid)
    dm_ok = True
    try:
        await context.bot.send_message(
            uid, "✅ You've been unbanned. Send /start to get access again.")
    except TelegramError:
        dm_ok = False
    event(update.effective_user.id, "unban", label(uid))
    await msg.reply_text(
        f"✅ Unbanned {label(uid, True)}\n"
        f"Private channel: {'✅' if not err else '⚠️ ' + escape(err)}\n"
        f"DM: {'sent' if dm_ok else 'not delivered'}",
        parse_mode=ParseMode.HTML)


async def appeal_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if not ban_info(uid):
        await q.message.reply_text("You're not banned.")
        return
    with db() as c:
        last = c.execute("SELECT status, created_at FROM appeals WHERE user_id=? "
                         "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    if last and (last["status"] == "open" or time.time() - last["created_at"] < 86400):
        await q.message.reply_text(
            "You already sent an appeal. Please wait for the admins to review it.")
        return
    context.user_data["awaiting"] = ("appeal", time.time())
    await q.message.reply_text(
        "Write your appeal in one message and I'll send it to the admins.")


async def submit_appeal(context, user, msg):
    reply = msg.reply_text
    if not ban_info(user.id):
        await reply("You're not banned.")
        return
    text = (msg.text or msg.caption or "").strip()[:800]
    if not text:
        context.user_data["awaiting"] = ("appeal", time.time())
        await reply("Please write your appeal as text.")
        return
    if not ADMIN_GROUP_ID:
        await reply("Appeals aren't set up right now.")
        return
    now = int(time.time())
    with db() as c:
        last = c.execute("SELECT status, created_at FROM appeals WHERE user_id=? "
                         "ORDER BY id DESC LIMIT 1", (user.id,)).fetchone()
        if last and (last["status"] == "open" or now - last["created_at"] < 86400):
            await reply("You already sent an appeal. Please wait for the admins to review it.")
            return
        aid = c.execute("INSERT INTO appeals(user_id,text,created_at) VALUES(?,?,?)",
                        (user.id, text, now)).lastrowid
    info = ban_info(user.id)
    card = (f"📨 <b>Ban appeal</b> (#{aid})\n"
            f"From: {label_user(user, True)}\n"
            f"Banned: {ft(info['banned_at'])} ({escape(info['ban_reason'] or '-')})\n\n"
            f"{escape(text)}")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Unban", callback_data=f"ap:{aid}:ok"),
        InlineKeyboardButton("❌ Reject", callback_data=f"ap:{aid}:no"),
    ]])
    try:
        sent = await post_card(context.bot, ADMIN_GROUP_ID, card,
                               None if msg.text else msg, markup)
    except TelegramError:
        log.exception("Appeal card failed")
        with db() as c:
            c.execute("DELETE FROM appeals WHERE id=?", (aid,))
        await reply("Couldn't send your appeal right now. Try again later.")
        return
    with db() as c:
        c.execute("UPDATE appeals SET admin_msg_id=? WHERE id=?", (sent.message_id, aid))
    save_threads([sent.message_id], user.id, "appeal")
    event(user.id, "appeal", f"#{aid}")
    await reply("Appeal sent. You'll get a message here once the admins have reviewed it.")


async def append_footer(q, footer):
    m = q.message
    try:
        if m.text_html:
            await q.edit_message_text(f"{m.text_html}\n\n{footer}", parse_mode=ParseMode.HTML)
        elif m.caption_html:
            await q.edit_message_caption(
                caption=f"{m.caption_html}\n\n{footer}", parse_mode=ParseMode.HTML)
        else:
            await q.edit_message_reply_markup(reply_markup=None)
    except TelegramError as e:
        log.warning("Couldn't update appeal card: %s", e)


async def appeal_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not await admin_guard(update, context):
        return
    _, aid, action = q.data.split(":")
    aid = int(aid)
    status = "accepted" if action == "ok" else "rejected"
    with db() as c:
        cur = c.execute("UPDATE appeals SET status=?, handled_by=? WHERE id=? AND status='open'",
                        (status, q.from_user.id, aid))
        row = c.execute("SELECT * FROM appeals WHERE id=?", (aid,)).fetchone()
    if not row:
        await q.answer("Appeal not found.", show_alert=True)
        return
    if cur.rowcount == 0:
        who = label(row["handled_by"]) if row["handled_by"] else "someone"
        await q.answer(f"Already handled by {who}", show_alert=True)
        return
    await q.answer()
    with db() as c:
        c.execute("UPDATE contact_threads SET closed=1 WHERE admin_msg_id=?",
                  (row["admin_msg_id"],))
    uid = row["user_id"]
    err = ""
    if action == "ok":
        err = await do_unban(context, uid)
        dm = "✅ Your appeal was accepted. You've been unbanned. Send /start to get access again."
        footer = f"✅ Unbanned by {label_user(q.from_user, True)}"
    else:
        dm = "❌ Your appeal was rejected."
        footer = f"❌ Rejected by {label_user(q.from_user, True)}"
    try:
        await context.bot.send_message(uid, dm)
    except TelegramError:
        footer += "\n(couldn't DM the user)"
    if err:
        footer += f"\n⚠️ Private channel unban failed: {escape(err)}"
    await append_footer(q, footer)
    event(q.from_user.id, f"appeal_{status}", f"#{aid} {label(uid)}")


async def version_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_guard(update, context):
        return
    await update.effective_message.reply_text(f"Running build {BUILD}")


def restore_database(path):
    """Replaces the live database with the file at `path`. Returns (user_count, error)."""
    try:
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        check = src.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            src.close()
            return None, f"That file is damaged ({check})."
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables:
            src.close()
            return None, "That doesn't look like a backup of this bot (no users table)."
        count = src.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    except sqlite3.DatabaseError as e:
        return None, f"That isn't a valid database file: {e}"

    if os.path.exists(DB_PATH):   # keep what is there now, just in case
        shutil.copy2(DB_PATH, DB_PATH + ".before-restore")
    dst = sqlite3.connect(DB_PATH, timeout=30)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    init_db()   # adds any tables/columns an older backup is missing
    return count, ""


async def restore_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply to a backup file (.sqlite3) with /restore. Owner only."""
    if not await admin_guard(update, context, owner=True, group=False):
        return
    msg = update.effective_message
    doc = msg.reply_to_message.document if msg.reply_to_message else None
    if not doc:
        await msg.reply_text("Reply to a backup file (.sqlite3) with /restore.")
        return
    if (doc.file_size or 0) > 19 * 1024 * 1024:
        await msg.reply_text("That file is too big for me to download (limit 20 MB).")
        return
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp.close()
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(tmp.name)
        count, err = await asyncio.to_thread(restore_database, tmp.name)
    except Exception as e:
        log.exception("Restore failed")
        await msg.reply_text(f"Restore failed: {escape(str(e))}")
        return
    finally:
        os.remove(tmp.name)
    if err:
        await msg.reply_text(f"❌ {escape(err)}\nNothing was changed.")
        return
    event(update.effective_user.id, "restore", f"{count} users")
    await msg.reply_text(
        f"✅ Database restored: {count} users.\n"
        "The previous database was kept as a .before-restore file on the volume.\n"
        "Send /stats to check, then /backup to save a fresh copy.")


# /recheck: tests every known user against Telegram and reports the real numbers

async def tg_call(fn, *args, **kw):
    """Calls Telegram, waiting once if it asks us to slow down."""
    try:
        return await fn(*args, **kw)
    except RetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await fn(*args, **kw)


async def probe_user(bot, uid):
    """'ok', 'blocked', 'deactivated', 'never' (never started the bot) or 'error'."""
    try:
        await tg_call(bot.send_chat_action, uid, "typing")   # sends no message
        return "ok"
    except Forbidden as e:
        s = str(e).lower()
        if "deactivated" in s:
            return "deactivated"
        if "initiate" in s:
            return "never"
        return "blocked"
    except BadRequest as e:
        return "never" if "not found" in str(e).lower() else "error"
    except TelegramError:
        return "error"


async def recheck_users(bot, progress=None):
    with db() as c:
        rows = c.execute("SELECT user_id, username, first_name, last_name FROM users "
                         "ORDER BY user_id").fetchall()
    now = int(time.time())
    out = {"ok": [], "blocked": [], "deactivated": [], "never": [], "error": []}
    chan = {"in": 0, "left": 0, "kicked": 0, "unknown": 0}
    refreshed = 0
    for n, r in enumerate(rows, 1):
        uid = r["user_id"]
        state = await probe_user(bot, uid)
        out[state].append(uid)
        with db() as c:
            if state == "ok":
                c.execute("UPDATE users SET blocked_at=NULL WHERE user_id=?", (uid,))
            elif state in ("blocked", "deactivated"):
                c.execute("UPDATE users SET blocked_at=COALESCE(blocked_at,?) WHERE user_id=?",
                          (now, uid))
            elif state == "never":   # they never opened a chat with the bot, so it can't message them
                c.execute("UPDATE users SET started_at=NULL, blocked_at=NULL WHERE user_id=?",
                          (uid,))
        if state in ("ok", "blocked"):   # refresh their current name and @username
            try:
                ch = await tg_call(bot.get_chat, uid)
                new = (ch.username or "", ch.first_name or "", ch.last_name or "")
                if new != (r["username"] or "", r["first_name"] or "", r["last_name"] or ""):
                    with db() as c:
                        c.execute("UPDATE users SET username=?, first_name=?, last_name=? "
                                  "WHERE user_id=?", (*new, uid))
                    refreshed += 1
            except TelegramError:
                pass
        try:   # are they in the private channel right now?
            m = await tg_call(bot.get_chat_member, PRIVATE_CHAT, uid)
            inside = is_in(m)
            with db() as c:
                c.execute("UPDATE users SET in_private=? WHERE user_id=?", (int(inside), uid))
            if inside:
                chan["in"] += 1
            elif m.status == ChatMemberStatus.BANNED:
                chan["kicked"] += 1
            else:
                chan["left"] += 1
        except TelegramError:
            chan["unknown"] += 1
        if progress and n % 40 == 0:
            await progress(n, len(rows))
        await asyncio.sleep(0.05)
    return rows, out, chan, refreshed


async def run_recheck(bot, bot_data, status, by):
    t0 = time.time()

    async def progress(n, total):
        try:
            await status.edit_text(f"🔍 Rechecking users... {n}/{total}")
        except TelegramError:
            pass

    try:
        rows, out, chan, refreshed = await recheck_users(bot, progress)
        try:
            members = await bot.get_chat_member_count(PRIVATE_CHAT)
        except TelegramError:
            members = None
        day_ago = int(time.time()) - 86400
        with db() as c:
            reach = c.execute("SELECT COUNT(*) FROM users WHERE started_at IS NOT NULL "
                              "AND blocked_at IS NULL AND banned_at IS NULL").fetchone()[0]
            banned = c.execute("SELECT COUNT(*) FROM users WHERE banned_at IS NOT NULL").fetchone()[0]
            new24 = c.execute("SELECT COUNT(*) FROM users WHERE first_seen>=?", (day_ago,)).fetchone()[0]
            rv = c.execute("SELECT COUNT(*), COALESCE(ROUND(AVG(rating),2),0) FROM reviews").fetchone()
        lines = [
            f"✅ Recheck done in {int(time.time() - t0)}s", "",
            f"👥 Users known: {len(rows)}",
            f"• Can be messaged: {len(out['ok'])}",
            f"• Blocked the bot: {len(out['blocked'])}",
            f"• Never started the bot: {len(out['never'])}",
            f"• Deactivated accounts: {len(out['deactivated'])}",
            f"• Couldn't check: {len(out['error'])}",
            f"• /broadcast would reach: {reach}",
            f"• Names refreshed: {refreshed}", "",
            "📢 Private channel",
            f"• Members according to Telegram: {members if members is not None else '?'} (includes admins)",
            f"• Known users inside: {chan['in']}",
        ]
        if members is not None:
            lines.append(f"• Members the bot has no record of: {max(0, members - chan['in'])}")
        lines += [
            f"• Known users who left: {chan['left']}",
            f"• Known users removed/banned from it: {chan['kicked']}",
            f"• Couldn't check: {chan['unknown']}", "",
            f"⭐ Reviews: {rv[0]} (average {rv[1]})",
            f"🚫 Banned: {banned}",
            f"🆕 First seen in the last 24h: {new24}",
        ]
        await status.edit_text("\n".join(lines))
        names = {"blocked": "Blocked the bot", "deactivated": "Deactivated accounts",
                 "never": "Never started the bot", "error": "Couldn't check"}
        txt = []
        for k, title in names.items():
            if out[k]:
                txt.append(f"== {title} ({len(out[k])}) ==")
                txt += [label(u) for u in out[k]]
                txt.append("")
        if txt:
            await bot.send_document(status.chat_id, io.BytesIO("\n".join(txt).encode()),
                                    filename="recheck-lists.txt",
                                    caption="Who is in each group")
        event(by, "recheck", f"users={len(rows)} blocked={len(out['blocked'])} "
                             f"never={len(out['never'])}")
    except Exception as e:
        log.exception("Recheck failed")
        try:
            await status.edit_text(f"❌ Recheck failed: {e}")
        except TelegramError:
            pass
    finally:
        bot_data["recheck_running"] = False


async def recheck_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner only. Checks everyone, refreshes names, and reports the real numbers."""
    if not await admin_guard(update, context, owner=True):
        return
    msg = update.effective_message
    if context.bot_data.get("recheck_running"):
        await msg.reply_text("A recheck is already running.")
        return
    context.bot_data["recheck_running"] = True
    status = await msg.reply_text("🔍 Rechecking all users, this takes a few minutes...")
    context.application.create_task(
        run_recheck(context.bot, context.bot_data, status, update.effective_user.id))


async def post_stop(app):
    """Runs when the bot is told to stop (redeploy/restart): one last backup to the owner."""
    if not OWNER_ID:
        return
    try:
        await asyncio.wait_for(send_backup(app.bot, OWNER_ID, "Backup on shutdown"), timeout=20)
    except Exception as e:
        log.warning("Shutdown backup failed: %s", e)


# Errors

async def on_error(update, context):
    """Logs every unhandled error and tells the admin group, so nothing fails silently."""
    err = context.error
    log.error("Unhandled error", exc_info=err)
    if isinstance(err, (NetworkError, RetryAfter)) or not ADMIN_GROUP_ID:
        return  # connection hiccups are not worth a message
    now = time.time()
    if now - context.bot_data.get("last_error_msg", 0) < 10:
        return
    context.bot_data["last_error_msg"] = now
    where = ""
    if isinstance(update, Update):
        if update.callback_query:
            where = f"\nButton: {update.callback_query.data}"
        elif update.effective_message and update.effective_message.text:
            where = f"\nMessage: {update.effective_message.text[:60]}"
    try:
        await context.bot.send_message(
            ADMIN_GROUP_ID, f"⚠️ Bot error: {type(err).__name__}: {str(err)[:300]}{where}")
    except TelegramError:
        pass


# Main

async def post_init(app):
    init_db()
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "Get access to the private channel"),
            BotCommand("ask", "Request a drop"),
            BotCommand("contact", "Message the admins"),
            BotCommand("help", "Show commands"),
        ])
    except TelegramError as e:
        log.warning("Couldn't set the command menu: %s", e)
    with db() as c:
        waiting = [r["id"] for r in c.execute(
            "SELECT id FROM requests WHERE dm_sent=0 "
            "AND status IN ('done','declined','denied')")]
    for rid in waiting:
        await send_request_dm(app.bot, rid)
    if BACKUP_HOURS > 0 and OWNER_ID:
        app.create_task(backup_loop(app))
    log.info("Bot started (build %s).", BUILD)


def main():
    app = (Application.builder().token(TOKEN).post_init(post_init).post_stop(post_stop)
           .concurrent_updates(True).build())

    # Scans every update (runs before all other handlers)
    app.add_handler(TypeHandler(Update, ban_gate), group=-2)
    app.add_handler(TypeHandler(Update, track_update), group=-1)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(verify_callback, pattern="^verify$"))
    app.add_handler(CallbackQueryHandler(
        lambda u, c: u.callback_query.answer("Already joined ✅", show_alert=False),
        pattern="^already_joined$"
    ))

    app.add_handler(CommandHandler("admpanel", admpanel))
    app.add_handler(CallbackQueryHandler(panel_home,     pattern="^panel_home$"))
    app.add_handler(CallbackQueryHandler(panel_callback, pattern="^panel_(stats|channels|admins|logs|help)$"))

    app.add_handler(CommandHandler("addrequired",    add_required))
    app.add_handler(CommandHandler("removerequired", remove_required))
    app.add_handler(CommandHandler("listrequired",   list_required))

    app.add_handler(CommandHandler("addadmin",    addadmin))
    app.add_handler(CommandHandler("removeadmin", removeadmin))
    app.add_handler(CommandHandler("listadmins",  listadmins))

    app.add_handler(CommandHandler("drop",      drop))
    app.add_handler(CommandHandler("dropr",     dropr))
    app.add_handler(CommandHandler("broadcast", broadcast))
    app.add_handler(CommandHandler("reminder",  reminder))
    app.add_handler(CallbackQueryHandler(send_confirm_callback, pattern=r"^send:\d+:(go|no)$"))
    app.add_handler(CommandHandler("backup",    backup_cmd))
    app.add_handler(CommandHandler("restore",   restore_cmd))
    app.add_handler(CommandHandler("recheck",   recheck_cmd))
    app.add_handler(CommandHandler("tickets",   tickets_cmd))
    app.add_handler(CallbackQueryHandler(tickets_page_callback, pattern=r"^tkpg:(\d+|cur)$"))
    app.add_handler(CommandHandler("say",       say_cmd))
    app.add_handler(CommandHandler("prv",       prv_cmd))
    app.add_handler(CommandHandler("stats",     stats))
    app.add_handler(CommandHandler("whois",     whois))
    app.add_handler(CommandHandler("pardon",    pardon))
    app.add_handler(CommandHandler("version",   version_cmd))
    app.add_handler(CommandHandler("ban",       ban_cmd))
    app.add_handler(CommandHandler("unban",     unban_cmd))

    app.add_handler(ChatMemberHandler(my_chat_member,     ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(chat_member_router, ChatMemberHandler.CHAT_MEMBER))

    app.add_handler(CommandHandler("contact", contact_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("ask", ask_cmd, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("requests", requests_cmd))
    app.add_handler(CallbackQueryHandler(requests_page_callback, pattern=r"^reqpg:(\d+|cur)$"))
    app.add_handler(CallbackQueryHandler(nadd_callback, pattern=r"^nadd:\d+:[ui]$"))
    app.add_handler(CallbackQueryHandler(nskip_callback, pattern=r"^nskip:\d+$"))
    app.add_handler(CallbackQueryHandler(appeal_callback, pattern="^appeal$"))
    app.add_handler(CallbackQueryHandler(appeal_decision, pattern=r"^ap:\d+:(ok|no)$"))
    app.add_handler(CallbackQueryHandler(menu_callback, pattern="^menu:(ask|support|review)$"))
    app.add_handler(CallbackQueryHandler(pending_callback, pattern="^pm:(ask|support|review)$"))
    app.add_handler(CallbackQueryHandler(get_access_callback, pattern="^get_access$"))
    app.add_handler(CallbackQueryHandler(say_reply_callback, pattern=r"^sayr:\d+$"))
    app.add_handler(CallbackQueryHandler(request_callback, pattern=r"^req:\d+:(done|no|den|ign)$"))
    app.add_handler(CallbackQueryHandler(support_callback, pattern="^sup:resolve$"))
    app.add_handler(CallbackQueryHandler(support_close_callback, pattern="^sup:close$"))
    app.add_handler(CallbackQueryHandler(rating_callback, pattern=r"^rv:\d+:[1-5]$"))
    app.add_handler(CallbackQueryHandler(rvskip_callback, pattern="^rvskip$"))
    app.add_handler(CallbackQueryHandler(review_remove_callback, pattern=r"^rvdel:\d+$"))
    app.add_handler(MessageHandler(
        filters.Chat(ADMIN_GROUP_ID) & filters.REPLY & ~filters.COMMAND, admin_reply))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & ~filters.COMMAND, private_message))
    app.add_handler(MessageHandler(
        filters.Chat(ADMIN_GROUP_ID) & filters.TEXT & ~filters.COMMAND, note_capture),
        group=1)
    app.add_handler(MessageHandler(
        filters.Chat(ADMIN_GROUP_ID) & ~filters.COMMAND, album_collect), group=2)

    app.add_error_handler(on_error)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
