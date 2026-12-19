# ---------------------------------------------------------------
# /restore  (owner only)
# Paste this block into bot.py right ABOVE the line:  # Errors
# Also add   import shutil   next to the other imports at the top.
# ---------------------------------------------------------------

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

# ---------------------------------------------------------------
# In main(), next to the  /backup  line, add:
#     app.add_handler(CommandHandler("restore", restore_cmd))
# In /help (Owner only section), after the /backup line, add:
#     "/restore: reply to a backup file to restore the database\n"
# ---------------------------------------------------------------
