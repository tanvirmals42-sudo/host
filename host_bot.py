#!/usr/bin/env python3
"""
Python Hosting Bot
  pip install pyTelegramBotAPI
  python3 host_bot.py
Token: BOT_TOKEN env variable; otherwise asked on first run.
"""
import ast, html, json, os, re, shutil, signal, subprocess, sys, threading, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

import telebot
from telebot.types import InlineKeyboardMarkup as KB, InlineKeyboardButton

ADMIN_ID = 5470323876
BASE = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parent / "hostdata"))
FILES = BASE / "files"
DB_FILE = BASE / "db.json"
CFG = BASE / "token.txt"
ISOLATED = os.name == "posix" and os.geteuid() == 0   # as root, each file runs as its own Linux user
MAX_UPLOAD = 1024 * 1024
MAX_LOG = 2 * 1024 * 1024
MEM_LIMIT = 1024 * 1024 * 1024

FILES.mkdir(parents=True, exist_ok=True)
os.chmod(BASE, 0o711)
os.chmod(FILES, 0o711)
try:
    os.chmod(__file__, 0o600)
except OSError:
    pass

def load_token():
    t = os.environ.get("BOT_TOKEN", "").strip()
    if t:
        return t
    if CFG.exists():
        return CFG.read_text().strip()
    t = input("Bot token: ").strip()
    CFG.write_text(t)
    os.chmod(CFG, 0o600)
    return t

bot = telebot.TeleBot(load_token(), parse_mode="HTML", num_threads=8)
lock = threading.RLock()
procs, busy, crashes = {}, set(), {}
esc = html.escape

# ---------- database ----------
db = {"users": {}, "files": {}, "next": 1, "icons": {}, "msg_icons": {},
      "settings": {"approval": True, "limit": 2, "maintenance": False}}
if DB_FILE.exists():
    db.update(json.loads(DB_FILE.read_text()))

def save():
    with lock:
        tmp = BASE / "db.tmp"
        tmp.write_text(json.dumps(db, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        tmp.replace(DB_FILE)

def user(u):
    with lock:
        d = db["users"].setdefault(str(u.id), {"banned": False})
        d["name"] = u.username or u.first_name or str(u.id)
        save()
        return d

def approval_on():
    return db["settings"]["approval"] or not ISOLATED

def notify(chat, text, kb=None):
    try:
        bot.send_message(chat, text, reply_markup=kb)
    except Exception as e:
        print("send:", e)

# ---------- paths / process ----------
def fdir(fid): return FILES / fid
def uid_of(fid): return 20000 + int(fid)

def child_env(fid):
    d = fdir(fid)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(d), "TMPDIR": str(d),
            "PYTHONPATH": str(d / "libs"), "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
            "LANG": "C.UTF-8"}

def run_as(fid):
    if not ISOLATED:
        return {}
    return {"user": uid_of(fid), "group": uid_of(fid), "extra_groups": []}

def own(fid):
    if ISOLATED:
        for p in [fdir(fid), *fdir(fid).rglob("*")]:
            os.chown(p, uid_of(fid), uid_of(fid), follow_symlinks=False)
    os.chmod(fdir(fid), 0o700)

def log(fid, text):
    path = fdir(fid) / "run.log"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", errors="replace") as f:
        f.write(text + "\n")
    if ISOLATED:
        os.chown(path, uid_of(fid), uid_of(fid), follow_symlinks=False)

def tail(fid, n=3000):
    try:
        fd = os.open(fdir(fid) / "run.log", os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            f.seek(max(0, os.fstat(fd).st_size - n))
            return f.read().decode(errors="replace")
    except OSError:
        return ""

def kill(fid):
    p = procs.pop(fid, None)
    if p:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
    if ISOLATED:   # stop every background process
        for d in Path("/proc").glob("[0-9]*"):
            try:
                if d.stat().st_uid == uid_of(fid):
                    os.kill(int(d.name), signal.SIGKILL)
            except OSError:
                pass

# ---------- package install ----------
ALIAS = {"telebot": "pyTelegramBotAPI", "telegram": "python-telegram-bot", "cv2": "opencv-python-headless",
         "PIL": "Pillow", "bs4": "beautifulsoup4", "dotenv": "python-dotenv", "Crypto": "pycryptodome",
         "yaml": "PyYAML", "sklearn": "scikit-learn", "dateutil": "python-dateutil", "discord": "discord.py",
         "googleapiclient": "google-api-python-client", "jwt": "PyJWT", "fitz": "PyMuPDF",
         "docx": "python-docx", "websocket": "websocket-client", "telethon": "Telethon"}
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,_-]+\])?([<>=!~]=?[A-Za-z0-9.*]+)?$")

def pip_install(fid, pkg):
    if not PKG_RE.match(pkg):
        return False, "Invalid package name"
    cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade",
           "--target", str(fdir(fid) / "libs"), pkg]
    try:
        r = subprocess.run(cmd, cwd=fdir(fid), env=child_env(fid), capture_output=True,
                           text=True, timeout=600, **run_as(fid))
        return r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    except Exception as e:
        return False, str(e)

def missing_modules(fid):
    try:
        tree = ast.parse((fdir(fid) / "main.py").read_bytes())
    except (SyntaxError, ValueError):
        return []
    mods = set()
    # top-level imports only; others are caught from the error
    for n in tree.body:
        if isinstance(n, ast.Import):
            mods.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            mods.add(n.module.split(".")[0])
    mods -= set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)
    if not mods:
        return []
    code = "import importlib.util as u,sys\nprint(' '.join(m for m in sys.argv[1:] if u.find_spec(m) is None))"
    r = subprocess.run([sys.executable, "-c", code, *sorted(mods)], cwd=BASE if not ISOLATED else fdir(fid),
                       env=child_env(fid), capture_output=True, text=True, timeout=60, **run_as(fid))
    return r.stdout.split()

def install_module(fid, mod):
    f = db["files"][fid]
    pkg = ALIAS.get(mod, mod)
    notify(f["owner"], f"📦 Installing <code>{esc(pkg)}</code>...")
    ok, out = pip_install(fid, pkg)
    notify(f["owner"], f"{'✅' if ok else '❌'} <code>{esc(pkg)}</code>" +
           ("" if ok else f"\n<pre>{esc(out[-800:])}</pre>"))
    return ok

# ---------- start / stop ----------
def spawn(fid):
    out = os.open(fdir(fid) / "run.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    if ISOLATED:
        os.fchown(out, uid_of(fid), uid_of(fid))
    p = subprocess.Popen([sys.executable, "-u", "main.py"], cwd=fdir(fid), env=child_env(fid),
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True, **run_as(fid))
    os.close(out)
    try:
        import resource
        resource.prlimit(p.pid, resource.RLIMIT_FSIZE, (200 * 1024 * 1024,) * 2)
        if ISOLATED:
            resource.prlimit(p.pid, resource.RLIMIT_AS, (MEM_LIMIT,) * 2)
            resource.prlimit(p.pid, resource.RLIMIT_NPROC, (100, 100))
    except Exception as e:
        print("limit:", e)
    procs[fid] = p

def start(fid):
    with lock:
        f = db["files"].get(fid)
        if not f or fid in busy or fid in procs:
            return
        if not f["approved"] or db["users"].get(str(f["owner"]), {}).get("banned"):
            return
        busy.add(fid)
        f["on"] = True
        save()
    def job():
        try:
            for m in missing_modules(fid):
                if not f["on"]:
                    return
                install_module(fid, m)
            with lock:
                if f["on"] and fid in db["files"]:
                    spawn(fid)
                    notify(f["owner"], f"▶️ <b>{esc(f['name'])}</b> started")
        except Exception as e:
            notify(f["owner"], f"❌ Could not start: {esc(str(e))}")
        finally:
            busy.discard(fid)
    threading.Thread(target=job, daemon=True).start()

def stop(fid):
    with lock:
        if fid in db["files"]:
            db["files"][fid]["on"] = False
            save()
        kill(fid)

def delete(fid):
    stop(fid)
    if fid in busy:
        return False
    with lock:
        db["files"].pop(fid, None)
        save()
    shutil.rmtree(fdir(fid), ignore_errors=True)
    return True

def monitor():
    tried = set()
    while True:
        time.sleep(5)
        try:
            for fid, p in list(procs.items()):
                logf = fdir(fid) / "run.log"
                if not logf.is_symlink() and logf.exists() and logf.stat().st_size > MAX_LOG:
                    os.truncate(logf, 0)
                if p.poll() is None:
                    continue
                with lock:
                    if procs.get(fid) is not p:
                        continue
                    kill(fid)
                f = db["files"][fid]
                m = re.findall(r"No module named '([\w]+)", tail(fid))
                if m and (fid, m[-1]) not in tried:
                    tried.add((fid, m[-1]))
                    busy.add(fid)
                    def fix(fid=fid, mod=m[-1]):
                        ok = install_module(fid, mod)
                        busy.discard(fid)
                        if ok and db["files"].get(fid, {}).get("on"):
                            log(fid, "--- restart ---")
                            start(fid)
                    threading.Thread(target=fix, daemon=True).start()
                    continue
                if p.returncode == 0:
                    f["on"] = False
                    save()
                    notify(f["owner"], f"⏹ <b>{esc(f['name'])}</b> finished and stopped")
                    continue
                times = [t for t in crashes.get(fid, []) if time.time() - t < 600] + [time.time()]
                crashes[fid] = times
                if len(times) >= 5:
                    stop(fid)
                    notify(f["owner"], f"🛑 <b>{esc(f['name'])}</b> keeps crashing, so it was stopped.\n"
                                       f"<pre>{esc(tail(fid, 1500))}</pre>")
                else:
                    start(fid)
        except Exception as e:
            print("monitor:", e)

# ---------- keyboards ----------
GREEN = {"start", "ok", "a_startall", "a_more"}
RED = {"stop", "del", "no", "a_stopall", "a_less", "e_del", "e_reset", "e_msgdel", "e_msgreset"}

def B(text, callback_data):
    key = callback_data.split(":")[0]
    style = "success" if key in GREEN else "danger" if key in RED else "primary"
    icon = db["icons"].get(key)
    if icon:   # drop the normal emoji when a premium one is set
        text = text.split(" ", 1)[-1]
    return InlineKeyboardButton(text, callback_data=callback_data, style=style, icon_custom_emoji_id=icon)

ICON_KEYS = ("my help adm start stop restart log del get ok no a_stats a_users a_files a_pending "
             "a_startall a_stopall a_approval a_maint a_less a_more a_cast a_backup a_emoji").split()
def main_kb(uid):
    k = KB(row_width=2)
    k.add(B("📂 My Files", callback_data="my"), B("❓ Help", callback_data="help"))
    if uid == ADMIN_ID:
        k.add(B("👑 Admin Panel", callback_data="adm"))
    return k

def file_kb(fid, admin):
    k = KB(row_width=3)
    k.add(B("▶️ Start", callback_data=f"start:{fid}"), B("⏹ Stop", callback_data=f"stop:{fid}"),
          B("🔄 Restart", callback_data=f"restart:{fid}"))
    k.add(B("📜 Log", callback_data=f"log:{fid}"), B("🗑 Delete", callback_data=f"del:{fid}"))
    if admin:
        k.add(B("⬇️ Get File", callback_data=f"get:{fid}"), B("✅ Approve", callback_data=f"ok:{fid}"),
              B("❌ Reject", callback_data=f"no:{fid}"))
    return k

def file_text(fid):
    f = db["files"][fid]
    state = ("⏳ Waiting for approval" if not f["approved"] else "⚙️ Preparing" if fid in busy
             else "🟢 Running" if fid in procs else "🔴 Stopped")
    return f"📄 <b>{esc(f['name'])}</b>  #{fid}\nOwner: <code>{f['owner']}</code>\n{state}"

def admin_kb():
    s = db["settings"]
    k = KB(row_width=2)
    k.add(B("📊 Status", callback_data="a_stats"), B("👥 Users", callback_data="a_users"))
    k.add(B("📂 All Files", callback_data="a_files"), B("⏳ Pending", callback_data="a_pending"))
    k.add(B("▶️ Start All", callback_data="a_startall"), B("⏹ Stop All", callback_data="a_stopall"))
    k.add(B(f"🔐 Approval: {'ON' if approval_on() else 'OFF'}", callback_data="a_approval"),
          B(f"🛠 Maintenance: {'ON' if s['maintenance'] else 'OFF'}", callback_data="a_maint"))
    k.add(B("➖ Limit", callback_data="a_less"), B(f"➕ Limit ({s['limit']})", callback_data="a_more"))
    k.add(B("📢 Broadcast", callback_data="a_cast"), B("💾 DB Backup", callback_data="a_backup"))
    k.add(B("✨ Premium Emoji", callback_data="a_emoji"))
    return k

HELP = ("<b>How to use:</b>\n1) Send a <code>.py</code> file\n2) Packages are installed automatically\n"
        "3) Control it from 📂 My Files\n\nManual install: <code>/pip FILE_ID PACKAGE</code>")

def allowed(chat, u):
    d = user(u)
    if u.id == ADMIN_ID:
        return True
    if d["banned"]:
        notify(chat, "🚫 You are banned")
        return False
    if db["settings"]["maintenance"]:
        notify(chat, "🛠 Under maintenance, please try later")
        return False
    return True

# premium emoji inside message text: normal emoji -> premium ID
def premium(text):
    icons = db["msg_icons"]
    if not icons:
        return text
    pat = "|".join(re.escape(k) for k in sorted(icons, key=len, reverse=True))
    parts = re.split(r"(<pre>.*?</pre>|<code>.*?</code>)", text, flags=re.S)   # leave logs/code alone
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(f"({pat})\ufe0f?",
                          lambda m: f'<tg-emoji emoji-id="{icons[m[1]]}">{m[0]}</tg-emoji>', parts[i])
    return "".join(parts)

_send = bot.send_message
def send_premium(chat, text, *args, **kwargs):
    try:
        return _send(chat, premium(text), *args, **kwargs)
    except telebot.apihelper.ApiTelegramException:
        return _send(chat, text, *args, **kwargs)   # fall back to normal emoji
bot.send_message = send_premium

def msg_emoji_save(m):
    if m.from_user.id != ADMIN_ID:
        return
    raw = (m.text or "").encode("utf-16-le")   # Telegram offsets are UTF-16
    found = {}
    for e in m.entities or []:
        if e.type == "custom_emoji":
            char = raw[2 * e.offset:2 * (e.offset + e.length)].decode("utf-16-le")
            found[char.replace("\ufe0f", "")] = e.custom_emoji_id
    if not found:
        return notify(m.chat.id, "❌ No premium emoji found. Cancelled.")
    db["msg_icons"].update(found)
    save()
    notify(m.chat.id, f"✅ Saved for messages: {' '.join(found)}", msg_emoji_kb())

def msg_emoji_kb():
    k = KB(row_width=3)
    k.add(B("➕ Add", callback_data="e_msgadd"))
    k.add(*[B(f"➖ {c}", callback_data=f"e_msgdel:{c}") for c in db["msg_icons"]])
    k.add(B("🗑 Remove All", callback_data="e_msgreset"))
    return k

def emoji_kb():
    k = KB(row_width=2)
    for key in ICON_KEYS:
        row = [B(f"{'✅' if key in db['icons'] else '➕'} {key}", callback_data=f"e_add:{key}")]
        if key in db["icons"]:
            row.append(B(f"➖ Remove {key}", callback_data=f"e_del:{key}"))
        k.row(*row)
    k.add(B("🗑 Remove All", callback_data="e_reset"))
    k.add(B("💬 Message Emoji", callback_data="e_msg"))
    return k

def emoji_save(m, key):
    if m.from_user.id != ADMIN_ID:
        return
    ids = [e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"]
    if not ids:
        return notify(m.chat.id, "❌ No premium emoji found. Cancelled.", emoji_kb())
    try:
        test = InlineKeyboardButton("Preview", callback_data="help", icon_custom_emoji_id=ids[0])
        bot.send_message(m.chat.id, f"✅ Added to <b>{key}</b>", reply_markup=KB().add(test))
    except Exception as e:
        return notify(m.chat.id, f"❌ Telegram rejected this emoji: {esc(str(e))}")
    db["icons"][key] = ids[0]
    save()

def emoji_action(c, chat):
    act, _, key = c.data.partition(":")
    if act == "e_add" and key in ICON_KEYS:
        msg = bot.send_message(chat, f"Send one premium emoji for <b>{key}</b>")
        bot.register_next_step_handler(msg, emoji_save, key)
        return
    if act == "e_msg":
        return notify(chat, "💬 Premium emoji replace the matching normal emoji in messages.", msg_emoji_kb())
    if act == "e_msgadd":
        msg = bot.send_message(chat, "Send one or more premium emoji")
        return bot.register_next_step_handler(msg, msg_emoji_save)
    if act in ("e_msgdel", "e_msgreset"):
        if act == "e_msgdel":
            db["msg_icons"].pop(key, None)
        else:
            db["msg_icons"] = {}
        save()
        return bot.edit_message_reply_markup(chat, c.message.message_id, reply_markup=msg_emoji_kb())
    if act == "e_del":
        db["icons"].pop(key, None)
    elif act == "e_reset":
        db["icons"] = {}
    save()
    bot.edit_message_reply_markup(chat, c.message.message_id, reply_markup=emoji_kb())

# ---------- handlers ----------
@bot.message_handler(commands=["icon"], chat_types=["private"])
def cmd_icon(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = m.text.split()
    if a[1:] == ["reset"]:
        db["icons"] = {}
        save()
        return notify(m.chat.id, "✅ All premium emoji removed")
    ids = [e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"]
    if len(a) < 3 or a[1] not in ICON_KEYS or not ids:
        return notify(m.chat.id, "Usage: <code>/icon BUTTON 🔥</code> (use a premium emoji)\n"
                                 f"Buttons: <code>{' '.join(ICON_KEYS)}</code>\nRemove all: /icon reset")
    try:   # test first; only save if it works
        test = InlineKeyboardButton("Test", callback_data="help", icon_custom_emoji_id=ids[0])
        bot.send_message(m.chat.id, "✅ Saved", reply_markup=KB().add(test))
    except Exception as e:
        return notify(m.chat.id, f"❌ Telegram rejected this emoji: {esc(str(e))}")
    db["icons"][a[1]] = ids[0]
    save()

@bot.message_handler(commands=["start", "help", "admin"], chat_types=["private"])
def cmd_start(m):
    if not allowed(m.chat.id, m.from_user):
        return
    if m.text.startswith("/admin") and m.from_user.id == ADMIN_ID:
        return notify(m.chat.id, "👑 Admin Panel", admin_kb())
    notify(m.chat.id, "🐍 <b>Python 24/7 Hosting Bot</b>\n\n" + HELP, main_kb(m.from_user.id))

@bot.message_handler(commands=["ban", "unban"], chat_types=["private"])
def cmd_ban(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = m.text.split()
    if len(a) != 2 or a[1] not in db["users"] or a[1] == str(ADMIN_ID):
        return notify(m.chat.id, "Usage: /ban USER_ID")
    ban = a[0].startswith("/ban")
    db["users"][a[1]]["banned"] = ban
    save()
    if ban:
        for fid, f in list(db["files"].items()):
            if str(f["owner"]) == a[1]:
                stop(fid)
    notify(m.chat.id, "✅ Done")

@bot.message_handler(commands=["pip"], chat_types=["private"])
def cmd_pip(m):
    if not allowed(m.chat.id, m.from_user):
        return
    a = m.text.split()
    f = db["files"].get(a[1]) if len(a) == 3 else None
    if not f or m.from_user.id not in (f["owner"], ADMIN_ID) or not f["approved"]:
        return notify(m.chat.id, "Usage: <code>/pip FILE_ID PACKAGE</code> (approved files only)")
    if a[1] in busy:
        return notify(m.chat.id, "⚙️ Busy, try again shortly")
    busy.add(a[1])
    notify(m.chat.id, "📦 Installing...")
    try:
        ok, out = pip_install(a[1], a[2])
    finally:
        busy.discard(a[1])
    notify(m.chat.id, f"{'✅' if ok else '❌'}\n<pre>{esc(out[-1000:])}</pre>")

@bot.message_handler(content_types=["document"], chat_types=["private"])
def upload(m):
    u, doc = m.from_user, m.document
    if not allowed(m.chat.id, u):
        return
    name = re.sub(r"[^\w.\- ]", "_", doc.file_name or "")[-60:]
    if not name.lower().endswith(".py") or doc.file_size > MAX_UPLOAD:
        return notify(m.chat.id, "❌ Only .py files (max 1MB)")
    mine = sum(f["owner"] == u.id for f in db["files"].values())
    if u.id != ADMIN_ID and mine >= db["settings"]["limit"]:
        return notify(m.chat.id, "❌ File limit reached, delete an old file first")
    data = bot.download_file(bot.get_file(doc.file_id).file_path)
    with lock:
        fid = str(db["next"])
        db["next"] += 1
        fdir(fid).mkdir()
        (fdir(fid) / "main.py").write_bytes(data)
        own(fid)
        ok = u.id == ADMIN_ID or not approval_on()
        db["files"][fid] = {"owner": u.id, "name": name, "approved": ok, "on": False}
        save()
    notify(m.chat.id, file_text(fid), file_kb(fid, u.id == ADMIN_ID))
    if u.id != ADMIN_ID:
        bot.send_document(ADMIN_ID, doc.file_id, caption=file_text(fid), reply_markup=file_kb(fid, True))
    if ok:
        start(fid)

def broadcast(m):
    if m.from_user.id != ADMIN_ID or (m.text or "").startswith("/"):
        return notify(m.chat.id, "Cancelled")
    sent = 0
    for uid in list(db["users"]):
        try:
            bot.copy_message(int(uid), m.chat.id, m.message_id)
            sent += 1
        except Exception:
            pass
        time.sleep(0.05)
    notify(m.chat.id, f"📢 Sent to {sent} users")

def admin_action(c, chat):
    a, s = c.data[2:], db["settings"]
    if a == "stats":
        disk = shutil.disk_usage(BASE)
        notify(chat, f"👥 Users: {len(db['users'])}\n📂 Files: {len(db['files'])}\n🟢 Running: {len(procs)}\n"
                     f"💽 Free disk: {disk.free // 2**30} GB\n🔒 Isolation: {'ON' if ISOLATED else 'OFF'}")
    elif a == "users":
        rows = [f"<code>{i}</code> {esc(d.get('name', ''))} {'🚫' if d['banned'] else ''}"
                for i, d in db["users"].items()]
        for i in range(0, len(rows), 50):
            notify(chat, "\n".join(rows[i:i + 50]))
        notify(chat, "Ban: /ban ID\nUnban: /unban ID")
    elif a in ("files", "pending"):
        ids = [i for i, f in db["files"].items() if a == "files" or not f["approved"]]
        for i in ids[-30:]:
            notify(chat, file_text(i), file_kb(i, True))
        if not ids:
            notify(chat, "Nothing here")
    elif a == "startall":
        for i in list(db["files"]):
            start(i)
    elif a == "stopall":
        for i in list(db["files"]):
            stop(i)
        notify(chat, "⏹ All stopped")
    elif a == "emoji":
        notify(chat, "✨ <b>Premium Emoji</b>\nTap a button name to add or change its emoji.", emoji_kb())
    elif a == "cast":
        msg = bot.send_message(chat, "Send the message to broadcast (/cancel to abort)")
        bot.register_next_step_handler(msg, broadcast)
    elif a == "backup":
        save()
        with open(DB_FILE, "rb") as f:
            bot.send_document(chat, f)
    else:
        if a == "approval":
            if not ISOLATED:
                return notify(chat, "Approval cannot be turned off without root")
            s["approval"] = not s["approval"]
        elif a == "maint":
            s["maintenance"] = not s["maintenance"]
        elif a == "more":
            s["limit"] += 1
        elif a == "less":
            s["limit"] = max(1, s["limit"] - 1)
        save()
        bot.edit_message_reply_markup(chat, c.message.message_id, reply_markup=admin_kb())

@bot.callback_query_handler(func=lambda c: True)
def click(c):
    uid, chat = c.from_user.id, c.message.chat.id
    bot.answer_callback_query(c.id)
    if not allowed(chat, c.from_user):
        return
    if c.data == "help":
        return notify(chat, HELP)
    if c.data == "my":
        ids = [i for i, f in db["files"].items() if f["owner"] == uid]
        for i in ids:
            notify(chat, file_text(i), file_kb(i, uid == ADMIN_ID))
        return None if ids else notify(chat, "You have no files")
    if c.data == "adm" or c.data.startswith("a_"):
        if uid != ADMIN_ID:
            return
        return notify(chat, "👑 Admin Panel", admin_kb()) if c.data == "adm" else admin_action(c, chat)
    if c.data.startswith("e_"):
        return emoji_action(c, chat) if uid == ADMIN_ID else None
    act, _, fid = c.data.partition(":")
    f = db["files"].get(fid)
    if not f or uid not in (f["owner"], ADMIN_ID) or (act in ("ok", "no", "get") and uid != ADMIN_ID):
        return
    if act in ("start", "restart"):
        if not f["approved"]:
            return notify(chat, "⏳ Not approved by admin yet")
        crashes.pop(fid, None)
        if act == "restart":
            stop(fid)
        start(fid)
    elif act == "stop":
        stop(fid)
        notify(chat, "⏹ Stopped")
    elif act == "log":
        notify(chat, f"<pre>{esc(tail(fid)[-3000:] or 'Log is empty')}</pre>")
    elif act in ("del", "no"):
        owner = f["owner"]
        if not delete(fid):
            return notify(chat, "⚙️ Installation in progress, delete a bit later")
        notify(chat, "🗑 Deleted")
        if act == "no":
            notify(owner, "❌ Your file was not approved")
    elif act == "ok":
        f["approved"] = True
        save()
        notify(f["owner"], "✅ Your file was approved")
        start(fid)
    elif act == "get":
        path = fdir(fid) / "main.py"
        if not path.is_symlink():
            bot.send_document(chat, path.read_bytes(), visible_file_name=f["name"])

# ---------- run ----------
def web():   # for hosts such as Render
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
        def log_message(self, *a):
            pass
    HTTPServer(("0.0.0.0", int(os.environ["PORT"])), H).serve_forever()

if __name__ == "__main__":
    if os.environ.get("PORT"):
        threading.Thread(target=web, daemon=True).start()
    for fid, f in list(db["files"].items()):   # resume files after a restart
        if f["on"]:
            start(fid)
    threading.Thread(target=monitor, daemon=True).start()
    if not ISOLATED:
        notify(ADMIN_ID, "⚠️ No root, so user files cannot be isolated. "
                         "Do not approve any file without reading its code.")
    print("Bot running...")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
