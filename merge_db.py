"""
Merges old users into one database.

  python merge_db.py --base biggest.sqlite3 --out merged.sqlite3 \
      [--more older1.sqlite3 older2.sqlite3] [--export result.json] [--skip 123,456]

--base    the biggest / newest database (reviews, requests, drops come from this one)
--more    other old databases: only their USERS are merged in
--export  Telegram Desktop export of the admin group (result.json): adds every
          user id seen in the cards, as "started" so /broadcast reaches them
--skip    ids to leave out (your own id, other admins)
Then send merged.sqlite3 to the bot and reply to it with /restore.
"""
import argparse, json, re, sqlite3, sys, time
from datetime import datetime

ap = argparse.ArgumentParser()
ap.add_argument("--base", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--more", nargs="*", default=[])
ap.add_argument("--export")
ap.add_argument("--skip", default="")
a = ap.parse_args()
skip = {int(x) for x in a.skip.split(",") if x.strip().isdigit()}

# start from a copy of the base
src = sqlite3.connect(a.base); dst = sqlite3.connect(a.out)
src.backup(dst); src.close()
dst.row_factory = sqlite3.Row
ucols = [r["name"] for r in dst.execute("PRAGMA table_info(users)")]
added = updated = 0

def merge_row(r, cols):
    global added, updated
    uid = r["user_id"]
    if uid in skip:
        return
    cur = dst.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
    if not cur:
        use = [c for c in cols if c in ucols]
        dst.execute(f"INSERT INTO users({','.join(use)}) VALUES({','.join('?'*len(use))})",
                    [r[c] for c in use])
        added += 1
        return
    ch = False
    for c in ("started_at", "banned_at", "ban_reason", "username", "first_name"):
        if c in cols and c in ucols and not cur[c] and r[c]:
            dst.execute(f"UPDATE users SET {c}=? WHERE user_id=?", (r[c], uid)); ch = True
    if "strikes" in cols and "strikes" in ucols and (r["strikes"] or 0) > (cur["strikes"] or 0):
        dst.execute("UPDATE users SET strikes=? WHERE user_id=?", (r["strikes"], uid)); ch = True
    updated += ch

for path in a.more:
    o = sqlite3.connect(path); o.row_factory = sqlite3.Row
    try:
        cols = [r["name"] for r in o.execute("PRAGMA table_info(users)")]
        for r in o.execute("SELECT * FROM users"):
            merge_row(r, cols)
    except sqlite3.DatabaseError as e:
        print(f"skipped {path}: {e}")
    o.close()

# group export
if a.export:
    def flat(t):
        return t if isinstance(t, str) else "".join(
            x if isinstance(x, str) else x.get("text", "") for x in t)
    pat = re.compile(r"(@[A-Za-z0-9_]{3,32}|no username)\s*\((\d{5,15})\)")
    seen, bans = {}, {}
    data = json.load(open(a.export, encoding="utf-8"))
    for m in data.get("messages", []):
        text = flat(m.get("text", ""))
        if not text:
            continue
        ts = int(m.get("date_unixtime") or time.time())
        found = [(n, int(i)) for n, i in pat.findall(text)]
        if text.startswith("🚫 Banned") and found:
            bans[found[0][1]] = ts
            continue
        if text.startswith("✅ Unbanned") and found:
            bans.pop(found[0][1], None)
            continue
        for name, uid in found:
            if uid in skip:
                continue
            u = seen.setdefault(uid, {"name": "", "ts": ts})
            if name.startswith("@"):
                u["name"] = name[1:]
            u["ts"] = min(u["ts"], ts)
    new = 0
    for uid, u in seen.items():
        cur = dst.execute("SELECT started_at, username FROM users WHERE user_id=?", (uid,)).fetchone()
        if not cur:
            dst.execute("INSERT INTO users(user_id,username,first_name,started_at,first_seen,last_seen) "
                        "VALUES(?,?,?,?,?,?)", (uid, u["name"], "", u["ts"], u["ts"], u["ts"]))
            new += 1
        else:
            if not cur["started_at"]:
                dst.execute("UPDATE users SET started_at=? WHERE user_id=?", (u["ts"], uid))
            if not cur["username"] and u["name"]:
                dst.execute("UPDATE users SET username=? WHERE user_id=?", (u["name"], uid))
    for uid, ts in bans.items():
        if uid in skip:
            continue
        if not dst.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone():
            dst.execute("INSERT INTO users(user_id,username,first_name,first_seen,last_seen) "
                        "VALUES(?,?,?,?,?)", (uid, "", "", ts, ts))
        dst.execute("UPDATE users SET banned_at=COALESCE(banned_at,?) WHERE user_id=?", (ts, uid))
    print(f"export: {len(seen)} ids found, {new} new, {len(bans)} still banned")

dst.commit()
total = dst.execute("SELECT COUNT(*) FROM users").fetchone()[0]
print(f"done: +{added} users from other databases, {updated} updated, {total} users in {a.out}")
