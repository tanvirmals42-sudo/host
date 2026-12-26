#!/usr/bin/env python3
"""
Python Hosting Bot
  pip install pyTelegramBotAPI
  python3 host_bot.py
টোকেন: BOT_TOKEN env variable, না থাকলে প্রথমবার চালানোর সময় চাইবে।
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
ISOLATED = os.name == "posix" and os.geteuid() == 0   # root হলে প্রতিটি ফাইল আলাদা Linux user-এ চলবে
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
db = {"users": {}, "files": {}, "next": 1, "icons": {},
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
    if ISOLATED:   # ব্যাকগ্রাউন্ডে থাকা সব process বন্ধ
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
        return False, "ভুল প্যাকেজ নাম"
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
    # শুধু ফাইলের উপরের স্তরের import; বাকিগুলো error এলে ধরা হবে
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
    notify(f["owner"], f"📦 <code>{esc(pkg)}</code> ইনস্টল হচ্ছে...")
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
                    notify(f["owner"], f"▶️ <b>{esc(f['name'])}</b> চালু হয়েছে")
        except Exception as e:
            notify(f["owner"], f"❌ চালু করা যায়নি: {esc(str(e))}")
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
                    notify(f["owner"], f"⏹ <b>{esc(f['name'])}</b> কাজ শেষ করে বন্ধ হয়েছে")
                    continue
                times = [t for t in crashes.get(fid, []) if time.time() - t < 600] + [time.time()]
                crashes[fid] = times
                if len(times) >= 5:
                    stop(fid)
                    notify(f["owner"], f"🛑 <b>{esc(f['name'])}</b> বারবার ক্র্যাশ করছে, বন্ধ করা হলো।\n"
                                       f"<pre>{esc(tail(fid, 1500))}</pre>")
                else:
                    start(fid)
        except Exception as e:
            print("monitor:", e)

# ---------- keyboards ----------
GREEN = {"start", "ok", "a_startall", "a_more"}
RED = {"stop", "del", "no", "a_stopall", "a_less"}

def B(text, callback_data):
    key = callback_data.split(":")[0]
    style = "success" if key in GREEN else "danger" if key in RED else "primary"
    icon = db["icons"].get(key)
    if icon:   # premium emoji থাকলে সাধারণ emoji বাদ
        text = text.split(" ", 1)[-1]
    return InlineKeyboardButton(text, callback_data=callback_data, style=style, icon_custom_emoji_id=icon)

ICON_KEYS = ("my help adm start stop restart log del get ok no a_stats a_users a_files a_pending "
             "a_startall a_stopall a_approval a_maint a_less a_more a_cast a_backup").split()
def main_kb(uid):
    k = KB(row_width=2)
    k.add(B("📂 আমার ফাইল", callback_data="my"), B("❓ সাহায্য", callback_data="help"))
    if uid == ADMIN_ID:
        k.add(B("👑 অ্যাডমিন প্যানেল", callback_data="adm"))
    return k

def file_kb(fid, admin):
    k = KB(row_width=3)
    k.add(B("▶️ Start", callback_data=f"start:{fid}"), B("⏹ Stop", callback_data=f"stop:{fid}"),
          B("🔄 Restart", callback_data=f"restart:{fid}"))
    k.add(B("📜 Log", callback_data=f"log:{fid}"), B("🗑 Delete", callback_data=f"del:{fid}"))
    if admin:
        k.add(B("⬇️ ফাইল দেখুন", callback_data=f"get:{fid}"), B("✅ Approve", callback_data=f"ok:{fid}"),
              B("❌ Reject", callback_data=f"no:{fid}"))
    return k

def file_text(fid):
    f = db["files"][fid]
    state = ("⏳ অনুমোদনের অপেক্ষায়" if not f["approved"] else "⚙️ প্রস্তুত হচ্ছে" if fid in busy
             else "🟢 চলছে" if fid in procs else "🔴 বন্ধ")
    return f"📄 <b>{esc(f['name'])}</b>  #{fid}\nমালিক: <code>{f['owner']}</code>\n{state}"

def admin_kb():
    s = db["settings"]
    k = KB(row_width=2)
    k.add(B("📊 স্ট্যাটাস", callback_data="a_stats"), B("👥 ইউজার", callback_data="a_users"))
    k.add(B("📂 সব ফাইল", callback_data="a_files"), B("⏳ পেন্ডিং", callback_data="a_pending"))
    k.add(B("▶️ সব চালু", callback_data="a_startall"), B("⏹ সব বন্ধ", callback_data="a_stopall"))
    k.add(B(f"🔐 অনুমোদন: {'ON' if approval_on() else 'OFF'}", callback_data="a_approval"),
          B(f"🛠 মেইনটেন্যান্স: {'ON' if s['maintenance'] else 'OFF'}", callback_data="a_maint"))
    k.add(B("➖ লিমিট", callback_data="a_less"), B(f"➕ লিমিট ({s['limit']})", callback_data="a_more"))
    k.add(B("📢 ব্রডকাস্ট", callback_data="a_cast"), B("💾 ডাটাবেস ব্যাকআপ", callback_data="a_backup"))
    return k

HELP = ("<b>ব্যবহার:</b>\n1) একটি <code>.py</code> ফাইল পাঠান\n2) প্যাকেজ নিজে থেকেই ইনস্টল হবে\n"
        "3) 📂 আমার ফাইল থেকে নিয়ন্ত্রণ করুন\n\nম্যানুয়াল ইনস্টল: <code>/pip ফাইলআইডি প্যাকেজ</code>")

def allowed(chat, u):
    d = user(u)
    if u.id == ADMIN_ID:
        return True
    if d["banned"]:
        notify(chat, "🚫 আপনি ব্যান আছেন")
        return False
    if db["settings"]["maintenance"]:
        notify(chat, "🛠 মেইনটেন্যান্স চলছে, পরে চেষ্টা করুন")
        return False
    return True

# ---------- handlers ----------
@bot.message_handler(commands=["icon"], chat_types=["private"])
def cmd_icon(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = m.text.split()
    if a[1:] == ["reset"]:
        db["icons"] = {}
        save()
        return notify(m.chat.id, "✅ সব premium emoji সরানো হয়েছে")
    ids = [e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"]
    if len(a) < 3 or a[1] not in ICON_KEYS or not ids:
        return notify(m.chat.id, "ব্যবহার: <code>/icon বাটন 🔥</code> (premium emoji দিন)\n"
                                 f"বাটন: <code>{' '.join(ICON_KEYS)}</code>\nসরাতে: /icon reset")
    try:   # আগে পরীক্ষা, না চললে সেভ হবে না
        test = InlineKeyboardButton("Test", callback_data="help", icon_custom_emoji_id=ids[0])
        bot.send_message(m.chat.id, "✅ সেট হয়েছে", reply_markup=KB().add(test))
    except Exception as e:
        return notify(m.chat.id, f"❌ টেলিগ্রাম এই emoji নেয়নি: {esc(str(e))}")
    db["icons"][a[1]] = ids[0]
    save()

@bot.message_handler(commands=["start", "help", "admin"], chat_types=["private"])
def cmd_start(m):
    if not allowed(m.chat.id, m.from_user):
        return
    if m.text.startswith("/admin") and m.from_user.id == ADMIN_ID:
        return notify(m.chat.id, "👑 অ্যাডমিন প্যানেল", admin_kb())
    notify(m.chat.id, "🐍 <b>Python 24/7 Hosting Bot</b>\n\n" + HELP, main_kb(m.from_user.id))

@bot.message_handler(commands=["ban", "unban"], chat_types=["private"])
def cmd_ban(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = m.text.split()
    if len(a) != 2 or a[1] not in db["users"] or a[1] == str(ADMIN_ID):
        return notify(m.chat.id, "ব্যবহার: /ban ইউজারআইডি")
    ban = a[0].startswith("/ban")
    db["users"][a[1]]["banned"] = ban
    save()
    if ban:
        for fid, f in list(db["files"].items()):
            if str(f["owner"]) == a[1]:
                stop(fid)
    notify(m.chat.id, "✅ সম্পন্ন")

@bot.message_handler(commands=["pip"], chat_types=["private"])
def cmd_pip(m):
    if not allowed(m.chat.id, m.from_user):
        return
    a = m.text.split()
    f = db["files"].get(a[1]) if len(a) == 3 else None
    if not f or m.from_user.id not in (f["owner"], ADMIN_ID) or not f["approved"]:
        return notify(m.chat.id, "ব্যবহার: <code>/pip ফাইলআইডি প্যাকেজ</code> (অনুমোদিত ফাইল)")
    if a[1] in busy:
        return notify(m.chat.id, "⚙️ এখন ব্যস্ত, একটু পরে")
    busy.add(a[1])
    notify(m.chat.id, "📦 ইনস্টল হচ্ছে...")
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
        return notify(m.chat.id, "❌ শুধু .py ফাইল (সর্বোচ্চ 1MB)")
    mine = sum(f["owner"] == u.id for f in db["files"].values())
    if u.id != ADMIN_ID and mine >= db["settings"]["limit"]:
        return notify(m.chat.id, "❌ ফাইল লিমিট শেষ, আগেরটি ডিলিট করুন")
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
        return notify(m.chat.id, "বাতিল")
    sent = 0
    for uid in list(db["users"]):
        try:
            bot.copy_message(int(uid), m.chat.id, m.message_id)
            sent += 1
        except Exception:
            pass
        time.sleep(0.05)
    notify(m.chat.id, f"📢 {sent} জনকে পাঠানো হয়েছে")

def admin_action(c, chat):
    a, s = c.data[2:], db["settings"]
    if a == "stats":
        disk = shutil.disk_usage(BASE)
        notify(chat, f"👥 ইউজার: {len(db['users'])}\n📂 ফাইল: {len(db['files'])}\n🟢 চলছে: {len(procs)}\n"
                     f"💽 খালি জায়গা: {disk.free // 2**30} GB\n🔒 Isolation: {'ON' if ISOLATED else 'OFF'}")
    elif a == "users":
        rows = [f"<code>{i}</code> {esc(d.get('name', ''))} {'🚫' if d['banned'] else ''}"
                for i, d in db["users"].items()]
        for i in range(0, len(rows), 50):
            notify(chat, "\n".join(rows[i:i + 50]))
        notify(chat, "ব্যান: /ban আইডি\nআনব্যান: /unban আইডি")
    elif a in ("files", "pending"):
        ids = [i for i, f in db["files"].items() if a == "files" or not f["approved"]]
        for i in ids[-30:]:
            notify(chat, file_text(i), file_kb(i, True))
        if not ids:
            notify(chat, "কিছু নেই")
    elif a == "startall":
        for i in list(db["files"]):
            start(i)
    elif a == "stopall":
        for i in list(db["files"]):
            stop(i)
        notify(chat, "⏹ সব বন্ধ")
    elif a == "cast":
        msg = bot.send_message(chat, "যে মেসেজ পাঠাতে চান লিখুন (/cancel বাতিল)")
        bot.register_next_step_handler(msg, broadcast)
    elif a == "backup":
        save()
        with open(DB_FILE, "rb") as f:
            bot.send_document(chat, f)
    else:
        if a == "approval":
            if not ISOLATED:
                return notify(chat, "root ছাড়া অনুমোদন বন্ধ করা যাবে না")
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
        return None if ids else notify(chat, "কোনো ফাইল নেই")
    if c.data == "adm" or c.data.startswith("a_"):
        if uid != ADMIN_ID:
            return
        return notify(chat, "👑 অ্যাডমিন প্যানেল", admin_kb()) if c.data == "adm" else admin_action(c, chat)
    act, _, fid = c.data.partition(":")
    f = db["files"].get(fid)
    if not f or uid not in (f["owner"], ADMIN_ID) or (act in ("ok", "no", "get") and uid != ADMIN_ID):
        return
    if act in ("start", "restart"):
        if not f["approved"]:
            return notify(chat, "⏳ অ্যাডমিন অনুমোদন দেয়নি")
        crashes.pop(fid, None)
        if act == "restart":
            stop(fid)
        start(fid)
    elif act == "stop":
        stop(fid)
        notify(chat, "⏹ বন্ধ করা হয়েছে")
    elif act == "log":
        notify(chat, f"<pre>{esc(tail(fid)[-3000:] or 'লগ খালি')}</pre>")
    elif act in ("del", "no"):
        owner = f["owner"]
        if not delete(fid):
            return notify(chat, "⚙️ ইনস্টল চলছে, একটু পরে ডিলিট করুন")
        notify(chat, "🗑 ডিলিট হয়েছে")
        if act == "no":
            notify(owner, "❌ আপনার ফাইল অনুমোদন পায়নি")
    elif act == "ok":
        f["approved"] = True
        save()
        notify(f["owner"], "✅ আপনার ফাইল অনুমোদিত হয়েছে")
        start(fid)
    elif act == "get":
        path = fdir(fid) / "main.py"
        if not path.is_symlink():
            bot.send_document(chat, path.read_bytes(), visible_file_name=f["name"])

# ---------- run ----------
def web():   # Render-এর মতো হোস্টের জন্য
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
    for fid, f in list(db["files"].items()):   # রিস্টার্টের পর আগের ফাইল আবার চালু
        if f["on"]:
            start(fid)
    threading.Thread(target=monitor, daemon=True).start()
    if not ISOLATED:
        notify(ADMIN_ID, "⚠️ root নেই, তাই ইউজারদের ফাইল আলাদা করা যাচ্ছে না। "
                         "কোড না পড়ে কোনো ফাইল Approve করবেন না।")
    print("Bot running...")
    bot.infinity_polling(timeout=30, long_polling_timeout=30)
