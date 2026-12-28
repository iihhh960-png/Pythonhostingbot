import subprocess
import sys
import os
import sqlite3
import threading
import time
import re
import html as html_module
import atexit
import random
import string
import logging
import shutil
import stat
import json
import ast
import zipfile
from datetime import datetime, timedelta, timezone
from threading import Thread

MMT = timezone(timedelta(hours=6, minutes=30))


def now_mmt():
    return datetime.now(MMT).replace(tzinfo=None)


# ========== AUTO INSTALL ==========
required_modules = {
    'psutil': 'psutil',
    'telebot': 'pyTelegramBotAPI',
    'flask': 'flask',
}

for import_name, pip_name in required_modules.items():
    try:
        __import__(import_name)
    except ImportError:
        print(f"📦 Installing {pip_name}...")
        if import_name == 'psutil' and os.path.exists('/data/data/com.termux'):
            subprocess.check_call(['pkg', 'install', 'python-psutil', '-y'])
        else:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pip_name, "--break-system-packages"])

import psutil
import telebot
from telebot import types
from flask import Flask, send_from_directory, abort

E = html_module.escape

# ========== CONFIG (hardcoded) ==========
TOKEN = '9262468849:AAEWFeuDazUDlFFVuBLJn84y3lhn6AgpDgU'
OWNER_ID = 6736719959
ADMIN_ID = 6736719959
ADMIN_USERNAME = '@ZAMPO10'

FORCE_CHANNEL = "@ZwE_MO"
FORCE_CHANNEL_LINK = "https://t.me/ZwE_MO"
BOT_NAME = "ZwE-MO Free Hosting"

FLASK_PORT = 8080
PUBLIC_URL = ""

MEMBERSHIP_CACHE_SECONDS = 60
PREMIUM_USER_LIMIT = 999
MAX_UPLOAD_SIZE = 20 * 1024 * 1024
MAX_HTML_SIZE = 5 * 1024 * 1024
MAX_ZIP_FILES = 3000
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATABASE_PATH = os.path.join(BASE_DIR, 'zampo_bot.db')
UPLOAD_BOTS_DIR = os.path.join(BASE_DIR, 'upload_bots')
os.makedirs(UPLOAD_BOTS_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# ========== COLORED INLINE BUTTONS ==========
PRIMARY, SUCCESS, DANGER = 'primary', 'success', 'danger'

_orig_btn_to_dict = types.InlineKeyboardButton.to_dict


def _btn_to_dict(self):
    d = _orig_btn_to_dict(self)
    st = getattr(self, '_style', None)
    if st and 'style' not in d:
        d['style'] = st
    return d


types.InlineKeyboardButton.to_dict = _btn_to_dict


def btn(text, data=None, url=None, style=None):
    b = types.InlineKeyboardButton(text=text, url=url, callback_data=data)
    if style:
        b._style = style
    return b


bot = telebot.TeleBot(TOKEN, threaded=True, num_threads=10)

# ========== GLOBAL STATE ==========
bot_scripts = {}
bot_scripts_lock = threading.Lock()
user_subscriptions = {}
user_files = {}
active_users = set()
admin_ids = {ADMIN_ID, OWNER_ID}
banned_users = set()
bot_locked = False
broadcast_messages = {}
force_join_enabled = True
FREE_USER_LIMIT = 1
membership_cache = {}
approval_messages = {}
conn = None

SUPPORTED_EXTENSIONS = {
    '.py': '🐍 Python',
    '.js': '🟨 JavaScript (Node.js)',
    '.html': '🌐 HTML',
    '.htm': '🌐 HTML',
    '.zip': '📦 ZIP Project'
}


class _Chat:
    def __init__(self, cid):
        self.id = cid


class Ctx:
    """Message-like object for background starts."""
    def __init__(self, chat_id):
        self.chat = _Chat(chat_id)
        self.message_id = None


def say(m, text, **kw):
    try:
        if getattr(m, 'message_id', None):
            return bot.reply_to(m, text, **kw)
        return bot.send_message(m.chat.id, text, **kw)
    except Exception as e:
        logger.warning(f"say failed: {e}")


# ========== FLASK ==========
app = Flask('')


@app.route('/')
def home():
    return f"⚡ {BOT_NAME} Hosting"


@app.route('/site/<int:uid>/<fname>/', defaults={'sub': ''})
@app.route('/site/<int:uid>/<fname>/<path:sub>')
def serve_site(uid, fname, sub):
    with bot_scripts_lock:
        info = bot_scripts.get(f"{uid}_{fname}")
    if not info or info.get('type') != 'html' or uid in banned_users:
        abort(404)
    root = info.get('site_dir')
    if not root or not os.path.isdir(root):
        abort(404)
    if not sub or sub.endswith('/'):
        sub = (sub or '') + 'index.html'
    return send_from_directory(root, sub)


def keep_alive():
    t = Thread(target=lambda: app.run(host='0.0.0.0', port=FLASK_PORT, threaded=True), daemon=True)
    t.start()


def get_public_base_url():
    return (PUBLIC_URL or f"http://localhost:{FLASK_PORT}").rstrip('/')


def has_public_url():
    return bool(PUBLIC_URL)


# ========== DATABASE ==========
class LockedCursor:
    def __init__(self, cur, lock):
        self._c = cur
        self._l = lock

    def execute(self, *a):
        with self._l:
            self._c.execute(*a)
        return self

    def executemany(self, *a):
        with self._l:
            self._c.executemany(*a)
        return self

    def fetchone(self):
        with self._l:
            return self._c.fetchone()

    def fetchall(self):
        with self._l:
            return self._c.fetchall()

    def __iter__(self):
        return iter(self.fetchall())


class LockedConn:
    def __init__(self, raw):
        self._raw = raw
        self._l = threading.RLock()

    def execute(self, *a):
        with self._l:
            return LockedCursor(self._raw.execute(*a), self._l)

    def executescript(self, s):
        with self._l:
            self._raw.executescript(s)

    def cursor(self):
        return LockedCursor(self._raw.cursor(), self._l)

    def commit(self):
        with self._l:
            self._raw.commit()

    def close(self):
        with self._l:
            self._raw.close()


def init_db():
    global conn
    try:
        conn = LockedConn(sqlite3.connect(DATABASE_PATH, check_same_thread=False))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
                verified INTEGER DEFAULT 0, banned INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id INTEGER PRIMARY KEY, expiry TEXT, file_limit INTEGER DEFAULT 999
            );
            CREATE TABLE IF NOT EXISTS user_files (
                user_id INTEGER, file_name TEXT, file_type TEXT, file_path TEXT,
                approved INTEGER DEFAULT 0, autostart INTEGER DEFAULT 0,
                UNIQUE(user_id, file_name)
            );
            CREATE TABLE IF NOT EXISTS active_users (user_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS subscription_keys (
                key_value TEXT PRIMARY KEY, days_valid INTEGER, max_uses INTEGER DEFAULT 1,
                used_count INTEGER DEFAULT 0, file_limit INTEGER DEFAULT 999
            );
            CREATE TABLE IF NOT EXISTS key_usage (key_value TEXT, user_id INTEGER, UNIQUE(key_value, user_id));
            CREATE TABLE IF NOT EXISTS bot_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT);
            CREATE TABLE IF NOT EXISTS premium_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, days INTEGER, price INTEGER, file_limit INTEGER
            );
        """)
        for col in ("approved INTEGER DEFAULT 0", "autostart INTEGER DEFAULT 0"):
            try:
                conn.execute(f"ALTER TABLE user_files ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass

        for key, val in {"free_user_limit": str(FREE_USER_LIMIT), "force_join_enabled": "1"}.items():
            conn.execute("INSERT OR IGNORE INTO bot_settings (setting_key, setting_value) VALUES (?,?)", (key, val))

        if conn.execute("SELECT COUNT(*) FROM premium_plans").fetchone()[0] == 0:
            conn.cursor().executemany(
                "INSERT INTO premium_plans (name, days, price, file_limit) VALUES (?,?,?,?)",
                [("📅 Weekly", 7, 3000, 2), ("📂 Bot File", -1, 50000, 0)])

        conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (OWNER_ID,))
        conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (ADMIN_ID,))
        conn.commit()
    except Exception as e:
        logger.error(f"❌ SQLite error: {e}", exc_info=True)
        sys.exit(1)


def load_data():
    global admin_ids, FREE_USER_LIMIT, force_join_enabled
    try:
        user_subscriptions.clear()
        for uid, expiry_str, fl in conn.execute("SELECT user_id, expiry, file_limit FROM subscriptions").fetchall():
            try:
                expiry = datetime(9999, 12, 31, 23, 59, 59) if expiry_str == '9999-12-31T23:59:59' \
                    else datetime.fromisoformat(expiry_str)
                if expiry > now_mmt():
                    user_subscriptions[uid] = {"expiry": expiry, "file_limit": fl}
                else:
                    conn.execute("DELETE FROM subscriptions WHERE user_id=?", (uid,))
            except Exception:
                pass

        user_files.clear()
        for uid, fn, ft, fp, ap in conn.execute(
                "SELECT user_id, file_name, file_type, file_path, approved FROM user_files").fetchall():
            user_files.setdefault(uid, []).append((fn, ft, fp, ap))

        active_users.clear()
        for (uid,) in conn.execute("SELECT user_id FROM active_users").fetchall():
            active_users.add(uid)

        admin_ids = {OWNER_ID, ADMIN_ID}
        for (uid,) in conn.execute("SELECT user_id FROM admins").fetchall():
            admin_ids.add(uid)

        banned_users.clear()
        for (uid,) in conn.execute("SELECT user_id FROM users WHERE banned=1").fetchall():
            banned_users.add(uid)

        for key, val in conn.execute("SELECT setting_key, setting_value FROM bot_settings").fetchall():
            if key == "free_user_limit":
                FREE_USER_LIMIT = int(val) if str(val).isdigit() else 1
            elif key == "force_join_enabled":
                force_join_enabled = val == "1"
        conn.commit()
    except Exception as e:
        logger.error(f"❌ Error loading data: {e}", exc_info=True)


init_db()
load_data()


def set_autostart(user_id, file_name, val):
    try:
        conn.execute("UPDATE user_files SET autostart=? WHERE user_id=? AND file_name=?",
                     (val, user_id, file_name))
        conn.commit()
    except Exception:
        pass


# ========== NODE.JS ==========
def install_nodejs():
    if shutil.which("node") and shutil.which("npm"):
        return True
    try:
        if os.path.exists('/data/data/com.termux'):
            subprocess.check_call(['pkg', 'install', 'nodejs', '-y'])
        else:
            for pre in (['sudo'], []):
                try:
                    subprocess.check_call(pre + ['apt-get', 'update'])
                    subprocess.check_call(pre + ['apt-get', 'install', '-y', 'nodejs', 'npm'])
                    break
                except Exception:
                    continue
    except Exception as e:
        logger.warning(f"Node.js install failed: {e}")
    return bool(shutil.which("node") and shutil.which("npm"))


# ========== SYSTEM ==========
def get_system_stats():
    try:
        cpu = psutil.cpu_percent(interval=0.3)
    except Exception:
        cpu = 0.0
    try:
        mem = psutil.virtual_memory()
        return {'cpu': cpu, 'ram_percent': mem.percent, 'ram_used': mem.used >> 20, 'ram_total': mem.total >> 20}
    except Exception:
        return {'cpu': cpu, 'ram_percent': 0, 'ram_used': 0, 'ram_total': 0}


# ========== BAN ==========
def is_user_banned(user_id):
    return user_id in banned_users


def ban_user(user_id):
    if user_id in admin_ids:
        return False, "❌ Admin ကို ban မလုပ်နိုင်ပါ"
    conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.execute("UPDATE users SET banned=1 WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM active_users WHERE user_id=?", (user_id,))
    conn.commit()
    banned_users.add(user_id)
    active_users.discard(user_id)
    stop_user_bots(user_id)
    return True, f"🚫 <code>{user_id}</code> ban လိုက်ပါပြီ"


def unban_user(user_id):
    if user_id not in banned_users:
        return False, "⚠️ ban မခံထားရပါ"
    conn.execute("UPDATE users SET banned=0 WHERE user_id=?", (user_id,))
    conn.commit()
    banned_users.discard(user_id)
    return True, f"✅ <code>{user_id}</code> unban ပြီး"


def stop_script(script_key):
    with bot_scripts_lock:
        info = bot_scripts.pop(script_key, None)
    if info:
        set_autostart(info.get('script_owner_id'), info.get('file_name'), 0)
        kill_process_tree(info)


def stop_user_bots(user_id):
    with bot_scripts_lock:
        keys = [k for k in bot_scripts if k.startswith(f"{user_id}_")]
    for k in keys:
        stop_script(k)


# ========== PREMIUM PLANS ==========
def get_all_premium_plans():
    rows = conn.execute("SELECT id, name, days, price, file_limit FROM premium_plans ORDER BY id").fetchall()
    return [{"id": r[0], "name": r[1], "days": r[2], "price": r[3], "file_limit": r[4]} for r in rows]


def add_premium_plan(name, days, price, file_limit):
    conn.execute("INSERT INTO premium_plans (name, days, price, file_limit) VALUES (?,?,?,?)",
                 (name, days, price, file_limit))
    conn.commit()


def delete_premium_plan(plan_id):
    conn.execute("DELETE FROM premium_plans WHERE id=?", (int(plan_id),))
    conn.commit()


# ========== SUBSCRIPTIONS ==========
def refresh_subscription(user_id):
    sub = user_subscriptions.get(user_id)
    if sub and sub['expiry'] <= now_mmt():
        user_subscriptions.pop(user_id, None)
        conn.execute("DELETE FROM subscriptions WHERE user_id=?", (user_id,))
        conn.commit()


def get_premium_expiry_text(user_id):
    refresh_subscription(user_id)
    sub = user_subscriptions.get(user_id)
    if not sub:
        return ""
    exp = sub['expiry']
    if exp >= datetime(9999, 12, 31, 23, 59, 59):
        return "⏳ Premium: တစ်သက်တာ"
    left = exp - now_mmt()
    return f"⏳ Premium: {exp.strftime('%Y-%m-%d %H:%M')} (ကျန် {left.days}ရက် {left.seconds // 3600}နာရီ)"


def subscription_watcher():
    while True:
        try:
            now = now_mmt()
            for uid, sub in list(user_subscriptions.items()):
                if sub['expiry'] <= now:
                    refresh_subscription(uid)
                    try:
                        bot.send_message(uid, "⏰ Premium ကုန်ဆုံးပါပြီ")
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Subscription watcher error: {e}")
        time.sleep(60)


def is_premium_user(user_id):
    refresh_subscription(user_id)
    return user_id in user_subscriptions


def get_user_status(user_id):
    if user_id == OWNER_ID:
        return "👑 ပိုင်ရှင်"
    if user_id in admin_ids:
        return "🛡️ အယ်မင်း"
    if is_premium_user(user_id):
        return "✨ Premium"
    return "🎯 Free"


def is_user_verified(user_id):
    if user_id in admin_ids:
        return True
    row = conn.execute("SELECT verified FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row[0] == 1)


def set_user_verified(user_id):
    conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.execute("UPDATE users SET verified=1 WHERE user_id=?", (user_id,))
    conn.commit()


def auto_approve_pending(user_id):
    conn.execute("UPDATE user_files SET approved=1 WHERE user_id=?", (user_id,))
    conn.commit()
    if user_id in user_files:
        user_files[user_id] = [(a, b, c, 1) for a, b, c, _ in user_files[user_id]]


def save_subscription(user_id, expiry, file_limit):
    expiry_str = '9999-12-31T23:59:59' if expiry >= datetime(9999, 12, 31, 23, 59, 59) else expiry.isoformat()
    conn.execute("INSERT OR REPLACE INTO subscriptions (user_id, expiry, file_limit) VALUES (?,?,?)",
                 (user_id, expiry_str, file_limit))
    conn.commit()
    user_subscriptions[user_id] = {'expiry': expiry, 'file_limit': file_limit}
    auto_approve_pending(user_id)


# ========== FORCE JOIN ==========
def check_force_join_and_access(user_id):
    if is_user_banned(user_id):
        return False
    if user_id in admin_ids or not force_join_enabled:
        return True
    return is_channel_member(user_id)


def is_channel_member(user_id, use_cache=True):
    if user_id in admin_ids:
        return True
    now = time.time()
    cached = membership_cache.get(user_id)
    if use_cache and cached and cached[1] and now - cached[0] < MEMBERSHIP_CACHE_SECONDS:
        return True
    try:
        m = bot.get_chat_member(FORCE_CHANNEL, user_id)
        ok = m.status in ('member', 'administrator', 'creator') or \
            (m.status == 'restricted' and getattr(m, 'is_member', False))
        membership_cache[user_id] = (now, ok)
        return ok
    except Exception as e:
        logger.error(f"Membership check error {user_id} ({FORCE_CHANNEL}): {e} - bot must be channel ADMIN")
        membership_cache.pop(user_id, None)
        return False


def verify_membership(user_id):
    ok = is_channel_member(user_id, use_cache=False)
    if ok and user_id not in admin_ids and not is_user_verified(user_id):
        set_user_verified(user_id)
    return ok


def create_force_join_message():
    return (f"🔐 <b>Channel Join လိုအပ်သည်</b>\n\n"
            f"📣 <b>{E(BOT_NAME)}</b>\n{FORCE_CHANNEL_LINK}")


def create_force_join_keyboard():
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(btn("📣 Channel Join", url=FORCE_CHANNEL_LINK, style=PRIMARY))
    m.add(btn("✅ စစ်ဆေးမည်", 'check_membership', style=SUCCESS))
    return m


# ========== STORAGE HELPERS ==========
def get_user_folder(user_id):
    p = os.path.join(UPLOAD_BOTS_DIR, str(user_id))
    os.makedirs(p, exist_ok=True)
    return p


def get_project_dir(user_folder, file_name):
    return os.path.join(user_folder, 'projects', file_name)


def get_log_path(user_folder, file_name):
    return os.path.join(user_folder, f"{file_name}.log")


def sanitize_filename(name):
    name = os.path.basename((name or '').replace('\\', '/'))
    stem, ext = os.path.splitext(name)
    stem = re.sub(r'[^A-Za-z0-9._-]', '_', stem).strip('._') or 'file'
    return stem[:30] + ext.lower()


def get_user_file_count(user_id):
    return len(user_files.get(user_id, []))


def get_user_file_limit(user_id):
    refresh_subscription(user_id)
    if user_id in admin_ids:
        return float('inf')
    if is_premium_user(user_id):
        limit = user_subscriptions[user_id].get('file_limit', PREMIUM_USER_LIMIT)
        return float('inf') if limit == 0 else limit
    return FREE_USER_LIMIT


def file_icon(file_name):
    return {'.py': '🐍', '.js': '🟨', '.html': '🌐', '.htm': '🌐', '.zip': '📦'}.get(
        os.path.splitext(file_name)[1].lower(), '📄')


def get_file_entry(user_id, file_name):
    for entry in user_files.get(user_id, []):
        if entry[0] == file_name:
            return entry
    return None


def is_file_approved(user_id, file_name):
    if user_id in admin_ids:
        return True
    entry = get_file_entry(user_id, file_name)
    return bool(entry and entry[3])


def count_running(user_id):
    return sum(1 for fn, ft, fp, ap in user_files.get(user_id, []) if ap and is_bot_running(user_id, fn))


# ========== KEYS ==========
def generate_subscription_key(days, file_limit):
    key = "ZWEMO-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=5))
    conn.execute("INSERT INTO subscription_keys (key_value, days_valid, max_uses, used_count, file_limit) VALUES (?,?,1,0,?)",
                 (key, days, file_limit))
    conn.commit()
    return key


def redeem_subscription_key(key_value, user_id):
    row = conn.execute("SELECT days_valid, max_uses, used_count, file_limit FROM subscription_keys WHERE key_value=?",
                       (key_value,)).fetchone()
    if not row:
        return False, "❌ Key မမှန်ပါ"
    days_valid, max_uses, used_count, file_limit = row
    if used_count >= max_uses:
        return False, "❌ Key သုံးပြီးသား"
    if conn.execute("SELECT COUNT(*) FROM key_usage WHERE key_value=? AND user_id=?",
                    (key_value, user_id)).fetchone()[0] > 0:
        return False, "❌ Key သုံးပြီးသား"

    refresh_subscription(user_id)
    current = user_subscriptions.get(user_id, {}).get('expiry', now_mmt())
    if current < now_mmt():
        current = now_mmt()
    if current >= datetime(9999, 12, 31, 23, 59, 59):
        days_valid = -1
    new_expiry = datetime(9999, 12, 31, 23, 59, 59) if days_valid == -1 else current + timedelta(days=days_valid)
    save_subscription(user_id, new_expiry, file_limit)

    conn.execute("UPDATE subscription_keys SET used_count = used_count + 1 WHERE key_value=?", (key_value,))
    conn.execute("INSERT INTO key_usage (key_value, user_id) VALUES (?,?)", (key_value, user_id))
    conn.commit()

    limit_d = "∞" if file_limit == 0 else str(file_limit)
    days_d = "တစ်သက်တာ" if days_valid == -1 else f"{days_valid} ရက်"
    exp_d = "တစ်သက်တာ" if days_valid == -1 else new_expiry.strftime('%Y-%m-%d %H:%M') + " MMT"
    return True, (f"✨ <b>Key အသက်ဝင်ပြီး</b>\n\n"
                  f"📅 {days_d}\n📁 {limit_d} ဖိုင်\n⏳ {exp_d}")


def delete_subscription_key(key_value):
    for (uid,) in conn.execute("SELECT user_id FROM key_usage WHERE key_value=?", (key_value,)).fetchall():
        conn.execute("DELETE FROM subscriptions WHERE user_id=?", (uid,))
        user_subscriptions.pop(uid, None)
    conn.execute("DELETE FROM subscription_keys WHERE key_value=?", (key_value,))
    conn.execute("DELETE FROM key_usage WHERE key_value=?", (key_value,))
    conn.commit()


def get_all_subscription_keys():
    rows = conn.execute("SELECT key_value, days_valid, max_uses, used_count, file_limit FROM subscription_keys").fetchall()
    return [{"key_value": r[0], "days_valid": r[1], "max_uses": r[2], "used_count": r[3], "file_limit": r[4]} for r in rows]

# ========== PROCESS MANAGEMENT ==========
def is_bot_running(script_owner_id, file_name):
    with bot_scripts_lock:
        info = bot_scripts.get(f"{script_owner_id}_{file_name}")
    if not info:
        return False
    if info.get('type') == 'html':
        return True
    proc = info.get('process')
    return bool(proc and proc.poll() is None)


def kill_process_tree(process_info):
    try:
        process = process_info.get('process')
        if process and hasattr(process, 'pid'):
            try:
                parent = psutil.Process(process.pid)
                for child in parent.children(recursive=True):
                    try:
                        child.kill()
                    except Exception:
                        pass
                try:
                    parent.kill()
                    parent.wait(timeout=5)
                except Exception:
                    pass
            except psutil.NoSuchProcess:
                pass
        if process_info.get('log_file'):
            try:
                process_info['log_file'].close()
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Kill error: {e}")


def script_watchdog():
    while True:
        time.sleep(20)
        try:
            dead = []
            with bot_scripts_lock:
                for k, i in list(bot_scripts.items()):
                    p = i.get('process')
                    if p and p.poll() is not None and (now_mmt() - i['start_time']).total_seconds() > 10:
                        dead.append(i)
                        bot_scripts.pop(k, None)
            for i in dead:
                try:
                    if i.get('log_file'):
                        i['log_file'].close()
                except Exception:
                    pass
                set_autostart(i['script_owner_id'], i['file_name'], 0)
                try:
                    bot.send_message(i['script_owner_id'],
                                     f"⚠️ <code>{E(i['file_name'])}</code> ရပ်သွားသည် (exit {i['process'].returncode})",
                                     parse_mode='HTML')
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Watchdog error: {e}")


def remove_file_artifacts(user_id, file_name, file_path):
    stop_script(f"{user_id}_{file_name}")
    uf = get_user_folder(user_id)
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except Exception:
        pass
    shutil.rmtree(get_project_dir(uf, file_name), ignore_errors=True)
    shutil.rmtree(os.path.join(uf, 'sites', file_name), ignore_errors=True)
    for extra in (get_log_path(uf, file_name), os.path.join(uf, f"{os.path.splitext(file_name)[0]}_patched.py")):
        try:
            if os.path.exists(extra):
                os.remove(extra)
        except Exception:
            pass


def make_run_env():
    env = os.environ.copy()
    env['PIP_BREAK_SYSTEM_PACKAGES'] = '1'
    env.pop('BOT_TOKEN', None)
    return env


def attempt_install_pip(module_name, message_obj):
    try:
        say(message_obj, f"🔧 <code>{E(module_name)}</code> ...", parse_mode='HTML')
        r = subprocess.run([sys.executable, '-m', 'pip', 'install', module_name, '--timeout', '60', '--retries', '3',
                            '--break-system-packages'],
                           capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=300)
        if r.returncode == 0:
            say(message_obj, f"✅ <code>{E(module_name)}</code>", parse_mode='HTML')
            return True
        say(message_obj, f"❌ <pre>{E((r.stderr or r.stdout or '')[-3000:])}</pre>", parse_mode='HTML')
        return False
    except Exception as e:
        say(message_obj, f"❌ {E(str(e))}", parse_mode='HTML')
        return False


def patch_script_for_replit(script_path, user_folder):
    try:
        with open(script_path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()
        patched = []
        for line in lines:
            if ('pip' in line and 'install' in line and '--break-system-packages' not in line
                    and ('subprocess' in line or 'check_call' in line or 'check_output' in line)):
                s = line.rstrip('\n')
                pos = s.rfind(']')
                if pos != -1:
                    line = s[:pos] + ", '--break-system-packages'" + s[pos:] + '\n'
            patched.append(line)
        base = os.path.splitext(os.path.basename(script_path))[0]
        out = os.path.join(user_folder, f"{base}_patched.py")
        with open(out, 'w', encoding='utf-8', errors='ignore') as f:
            f.writelines(patched)
        return out
    except Exception:
        return script_path


# ========== VALIDATION ==========
def validate_python_source(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            ast.parse(f.read(), filename=os.path.basename(path))
        return True, ''
    except SyntaxError as e:
        return False, f"SyntaxError: {e.msg} (line {e.lineno})"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def validate_js_source(path):
    node = shutil.which('node')
    if not node:
        return True, ''
    try:
        r = subprocess.run([node, '--check', path], capture_output=True, text=True,
                           encoding='utf-8', errors='ignore', timeout=30)
        if r.returncode == 0:
            return True, ''
        err = (r.stderr or r.stdout or '').strip()
        if 'Cannot use import statement' in err or "Unexpected token 'export'" in err:
            return True, ''
        return False, err[-500:]
    except Exception:
        return True, ''


def validate_html_source(path):
    try:
        size = os.path.getsize(path)
        if size == 0:
            return False, "ဖိုင်အလွတ်"
        if size > MAX_HTML_SIZE:
            return False, f"{MAX_HTML_SIZE >> 20}MB ထက်ကြီးသည်"
        with open(path, 'rb') as f:
            data = f.read()
        if b'\x00' in data:
            return False, "HTML မဟုတ်ပါ"
        text = data.decode('utf-8', errors='ignore')
        if '<' not in text or '>' not in text:
            return False, "HTML tag မတွေ့ပါ"
        return True, ''
    except Exception as e:
        return False, str(e)


def safe_extract_zip(zip_path, dest):
    try:
        if not zipfile.is_zipfile(zip_path):
            return False, "ZIP မမှန်ပါ"
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if not infos:
                return False, "ZIP အလွတ်"
            if len(infos) > MAX_ZIP_FILES:
                return False, f"ဖိုင် {MAX_ZIP_FILES} ထက်ပိုနေသည်"
            if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
                return False, f"ဖြေပြီး {MAX_ZIP_UNCOMPRESSED >> 20}MB ထက်ကြီးသည်"
            if any(i.flag_bits & 0x1 for i in infos):
                return False, "Password ခတ်ထားသော ZIP မထောက်ပံ့ပါ"
            bad = zf.testzip()
            if bad:
                return False, f"ပျက်စီးနေသည်: {bad}"

            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(dest, exist_ok=True)
            dest_real = os.path.realpath(dest)
            written = 0
            for info in infos:
                name = info.filename.replace('\\', '/')
                parts = [p for p in name.split('/') if p not in ('', '.')]
                if not parts or parts[0] == '__MACOSX':
                    continue
                if name.startswith('/') or re.match(r'^[A-Za-z]:', name) or '..' in parts:
                    shutil.rmtree(dest, ignore_errors=True)
                    return False, f"မလုံခြုံသော path: {name[:80]}"
                mode = (info.external_attr >> 16) & 0xFFFF
                if mode and stat.S_ISLNK(mode):
                    shutil.rmtree(dest, ignore_errors=True)
                    return False, f"Symlink ခွင့်မပြုပါ: {name[:80]}"
                target = os.path.realpath(os.path.join(dest_real, *parts))
                if target != dest_real and not target.startswith(dest_real + os.sep):
                    shutil.rmtree(dest, ignore_errors=True)
                    return False, f"မလုံခြုံသော path: {name[:80]}"
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info) as src, open(target, 'wb') as out:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_ZIP_UNCOMPRESSED:
                            shutil.rmtree(dest, ignore_errors=True)
                            return False, "ZIP ကန့်သတ်ချက်ကျော်သည်"
                        out.write(chunk)
        return True, ''
    except zipfile.BadZipFile:
        shutil.rmtree(dest, ignore_errors=True)
        return False, "ZIP ပျက်စီးနေသည်"
    except Exception as e:
        shutil.rmtree(dest, ignore_errors=True)
        return False, f"ZIP အမှား: {e}"


def find_project_root(d):
    cur = d
    for _ in range(3):
        try:
            entries = [e for e in os.listdir(cur) if e not in ('__MACOSX', '.DS_Store')]
        except Exception:
            break
        if len(entries) == 1 and os.path.isdir(os.path.join(cur, entries[0])):
            cur = os.path.join(cur, entries[0])
        else:
            break
    return cur


def detect_project(root):
    def isfile(rel):
        p = os.path.realpath(os.path.join(root, rel))
        return p.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(p)

    for n in ['main.py', 'bot.py', 'app.py', 'run.py', 'start.py', 'index.py', '__main__.py']:
        if isfile(n):
            return 'py', n, None

    pkg_main = None
    pkg_path = os.path.join(root, 'package.json')
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, 'r', encoding='utf-8', errors='ignore') as f:
                pkg_main = json.load(f).get('main')
        except Exception:
            pkg_main = None
    if isinstance(pkg_main, str) and pkg_main.endswith('.js') and isfile(pkg_main):
        return 'js', pkg_main, None
    for n in ['index.js', 'bot.js', 'main.js', 'app.js', 'server.js', 'start.js']:
        if isfile(n):
            return 'js', n, None

    try:
        top = [e for e in os.listdir(root) if os.path.isfile(os.path.join(root, e))]
    except Exception:
        top = []
    pys = [e for e in top if e.endswith('.py')]
    jss = [e for e in top if e.endswith('.js')]
    if len(pys) == 1:
        return 'py', pys[0], None
    if len(jss) == 1:
        return 'js', jss[0], None
    if isfile('index.html'):
        return 'html', 'index.html', None
    return None, None, "Entry file မတွေ့ပါ (main.py / bot.py / app.py / index.js / index.html)"


def count_files(d):
    return sum(len(files) for _, _, files in os.walk(d))


def validate_upload(tmp_path, ext, tmp_project):
    if ext == '.py':
        ok, err = validate_python_source(tmp_path)
        return (True, "🐍 Python စစ်ပြီး") if ok else (False, err)
    if ext == '.js':
        ok, err = validate_js_source(tmp_path)
        return (True, "🟨 JavaScript စစ်ပြီး") if ok else (False, err)
    if ext in ('.html', '.htm'):
        ok, err = validate_html_source(tmp_path)
        return (True, "🌐 HTML စစ်ပြီး") if ok else (False, err)
    if ext == '.zip':
        ok, err = safe_extract_zip(tmp_path, tmp_project)
        if not ok:
            return False, err
        root = find_project_root(tmp_project)
        kind, entry, err = detect_project(root)
        if not kind:
            shutil.rmtree(tmp_project, ignore_errors=True)
            return False, err
        if kind == 'py':
            ok, e = validate_python_source(os.path.join(root, entry))
            label = '🐍 Python'
        elif kind == 'js':
            ok, e = validate_js_source(os.path.join(root, entry))
            label = '🟨 Node.js'
        else:
            ok, e, label = True, '', '🌐 HTML'
        if not ok:
            shutil.rmtree(tmp_project, ignore_errors=True)
            return False, f"{entry}: {e}"
        return True, f"📦 {label} · {entry} · ဖိုင် {count_files(tmp_project)} ခု"
    return False, "မထောက်ပံ့သော အမျိုးအစား"


# ========== STATIC SITES ==========
def start_static_site(user_id, file_name, file_path, chat_id=None):
    try:
        ext = os.path.splitext(file_name)[1].lower()
        uf = get_user_folder(user_id)
        if ext == '.zip':
            pdir = get_project_dir(uf, file_name)
            if not os.path.isdir(pdir):
                return None
            site_dir = find_project_root(pdir)
            if not os.path.isfile(os.path.join(site_dir, 'index.html')):
                return None
        else:
            site_dir = os.path.join(uf, 'sites', file_name)
            shutil.rmtree(site_dir, ignore_errors=True)
            os.makedirs(site_dir, exist_ok=True)
            shutil.copyfile(file_path, os.path.join(site_dir, 'index.html'))
        key = f"{user_id}_{file_name}"
        with bot_scripts_lock:
            bot_scripts[key] = {
                'process': None, 'log_file': None, 'file_name': file_name, 'chat_id': chat_id,
                'script_owner_id': user_id, 'start_time': now_mmt(), 'user_folder': uf,
                'type': 'html', 'script_key': key, 'site_dir': site_dir
            }
        return f"{get_public_base_url()}/site/{user_id}/{file_name}/"
    except Exception as e:
        logger.error(f"Static site error: {e}", exc_info=True)
        return None


def restore_html_sites():
    for uid, files in list(user_files.items()):
        if is_user_banned(uid):
            continue
        for fn, ft, fp, approved in files:
            ext = os.path.splitext(fn)[1].lower()
            if not approved and uid not in admin_ids:
                continue
            if ext in ('.html', '.htm') and fp and os.path.exists(fp):
                start_static_site(uid, fn, fp)
            elif ext == '.zip':
                pdir = get_project_dir(get_user_folder(uid), fn)
                if os.path.isdir(pdir):
                    kind, _, _ = detect_project(find_project_root(pdir))
                    if kind == 'html':
                        start_static_site(uid, fn, fp)


def restore_scripts():
    rows = conn.execute("SELECT user_id, file_name, file_path FROM user_files WHERE autostart=1 AND approved=1").fetchall()
    for uid, fn, fp in rows:
        ext = os.path.splitext(fn)[1].lower()
        if is_user_banned(uid) or ext in ('.html', '.htm') or not fp or not os.path.exists(fp):
            continue
        threading.Thread(target=launch_file, args=(uid, fn, fp, Ctx(uid)), daemon=True).start()
        time.sleep(2)


# ========== PYTHON RUNNER ==========
def run_python_script(script_path, script_owner_id, user_folder, file_name, message_obj, attempt=1, workdir=None, patch=True):
    max_attempts = 3
    esc = E(file_name)
    if attempt > max_attempts:
        say(message_obj, f"❌ <code>{esc}</code>", parse_mode='HTML')
        return
    script_key = f"{script_owner_id}_{file_name}"
    log_file = None
    try:
        if not os.path.exists(script_path):
            say(message_obj, "❌ ဖိုင်မတွေ့ပါ")
            return
        cwd = workdir or user_folder
        log_file_path = get_log_path(user_folder, file_name)
        log_file = open(log_file_path, 'w', encoding='utf-8', errors='ignore')
        run_path = patch_script_for_replit(script_path, user_folder) if patch else script_path
        process = subprocess.Popen(
            [sys.executable, run_path], cwd=cwd, stdout=log_file, stderr=log_file,
            stdin=subprocess.PIPE, encoding='utf-8', errors='ignore', bufsize=1, env=make_run_env()
        )
        with bot_scripts_lock:
            bot_scripts[script_key] = {
                'process': process, 'log_file': log_file, 'file_name': file_name,
                'chat_id': message_obj.chat.id, 'script_owner_id': script_owner_id,
                'start_time': now_mmt(), 'user_folder': user_folder, 'type': 'py', 'script_key': script_key
            }
        time.sleep(3)
        if process.poll() is not None:
            log_file.flush()
            try:
                with open(log_file_path, 'r', encoding='utf-8', errors='ignore') as lf:
                    log_content = lf.read()
            except Exception:
                log_content = ''
            try:
                log_file.close()
            except Exception:
                pass
            PACKAGE_MAP = {
                'telegram': 'python-telegram-bot', 'cv2': 'opencv-python', 'sklearn': 'scikit-learn',
                'PIL': 'Pillow', 'bs4': 'beautifulsoup4', 'dotenv': 'python-dotenv', 'yaml': 'pyyaml',
                'Crypto': 'pycryptodome', 'gi': 'PyGObject'
            }
            install_pkg = None
            uninstall_pkg = None
            m1 = re.search(r"ModuleNotFoundError: No module named '([^']+)'", log_content)
            if m1:
                top = m1.group(1).split('.')[0]
                install_pkg = PACKAGE_MAP.get(top, top)
            if not install_pkg:
                m2 = re.search(r"ImportError: cannot import name '.+?' from '([^']+)'", log_content)
                if m2:
                    wrong = m2.group(1).split('.')[0]
                    if wrong in PACKAGE_MAP:
                        install_pkg = PACKAGE_MAP[wrong]
                        uninstall_pkg = wrong
            if not install_pkg:
                m3 = re.search(r"ImportError: No module named '([^']+)'", log_content)
                if m3:
                    top = m3.group(1).split('.')[0]
                    install_pkg = PACKAGE_MAP.get(top, top)
            with bot_scripts_lock:
                bot_scripts.pop(script_key, None)
            if install_pkg and attempt < max_attempts:
                if uninstall_pkg:
                    subprocess.run([sys.executable, '-m', 'pip', 'uninstall', uninstall_pkg, '-y',
                                    '--break-system-packages'], capture_output=True, timeout=60)
                if attempt_install_pip(install_pkg, message_obj):
                    threading.Thread(target=run_python_script,
                                     args=(script_path, script_owner_id, user_folder, file_name, message_obj, attempt + 1),
                                     kwargs={'workdir': workdir, 'patch': patch}, daemon=True).start()
                return
            say(message_obj, f"❌ <code>{esc}</code>\n<pre>{E(log_content[-800:])}</pre>", parse_mode='HTML')
            return
        set_autostart(script_owner_id, file_name, 1)
        say(message_obj, f"✅ <code>{esc}</code> 🐍 PID {process.pid}", parse_mode='HTML')
    except Exception as e:
        if log_file and not log_file.closed:
            log_file.close()
        say(message_obj, f"❌ <code>{esc}</code>: {E(str(e))}", parse_mode='HTML')
        with bot_scripts_lock:
            bot_scripts.pop(script_key, None)


# ========== JS RUNNER ==========
COMMONJS_FALLBACK = {'node-telegram-bot-api': '0.66.0'}
NODE_BUILTINS = {
    'assert', 'async_hooks', 'buffer', 'child_process', 'cluster', 'console', 'constants', 'crypto',
    'dgram', 'diagnostics_channel', 'dns', 'domain', 'events', 'fs', 'http', 'http2', 'https',
    'inspector', 'module', 'net', 'os', 'path', 'perf_hooks', 'process', 'punycode', 'querystring',
    'readline', 'repl', 'stream', 'string_decoder', 'sys', 'timers', 'tls', 'trace_events', 'tty',
    'url', 'util', 'v8', 'vm', 'wasi', 'worker_threads', 'zlib'
}


def run_js_script(script_path, script_owner_id, user_folder, file_name, message_obj, attempt=1, workdir=None):
    max_attempts = 3
    esc = E(file_name)
    if attempt > max_attempts:
        say(message_obj, f"❌ <code>{esc}</code>", parse_mode='HTML')
        return
    script_key = f"{script_owner_id}_{file_name}"
    if not shutil.which("node") or not shutil.which("npm"):
        say(message_obj, "❌ Node.js / npm မရှိပါ")
        return
    log_file = None
    try:
        if not os.path.exists(script_path):
            say(message_obj, "❌ ဖိုင်မတွေ့ပါ")
            return
        cwd = workdir or user_folder
        with open(script_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        required = set()
        for match in re.finditer(r"require\(\s*['\"]([^'\"]+)['\"]\s*\)", content):
            mod = match.group(1)
            if mod.startswith(('.', '/', 'node:')):
                continue
            pkg = '/'.join(mod.split('/')[:2]) if mod.startswith('@') else mod.split('/')[0]
            if pkg in NODE_BUILTINS or not re.fullmatch(r'(@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+', pkg):
                continue
            required.add(pkg)
        missing = [m for m in required if not os.path.exists(os.path.join(cwd, 'node_modules', m))]
        if missing:
            say(message_obj, f"📦 <code>{E(', '.join(missing))}</code>", parse_mode='HTML')
            try:
                subprocess.run(["npm", "install", "--save", "--no-audit", "--no-fund"] + missing,
                               cwd=cwd, check=False, timeout=300)
            except Exception as e:
                say(message_obj, f"❌ npm: {E(str(e))}", parse_mode='HTML')
                return
        log_file_path = get_log_path(user_folder, file_name)
        log_file = open(log_file_path, 'w', encoding='utf-8', errors='ignore')
        process = subprocess.Popen(
            ["node", script_path], cwd=cwd, stdout=log_file, stderr=log_file,
            stdin=subprocess.PIPE, encoding='utf-8', errors='ignore', bufsize=1, env=make_run_env()
        )
        with bot_scripts_lock:
            bot_scripts[script_key] = {
                'process': process, 'log_file': log_file, 'file_name': file_name,
                'chat_id': message_obj.chat.id, 'script_owner_id': script_owner_id,
                'start_time': now_mmt(), 'user_folder': user_folder, 'type': 'js', 'script_key': script_key
            }
        time.sleep(2)
        if process.poll() is not None:
            log_file.flush()
            try:
                with open(log_file_path, 'r', encoding='utf-8', errors='ignore') as lf:
                    log_content = lf.read()
            except Exception:
                log_content = ''
            try:
                log_file.close()
            except Exception:
                pass
            with bot_scripts_lock:
                bot_scripts.pop(script_key, None)
            if 'ERR_PACKAGE_PATH_NOT_EXPORTED' in log_content and attempt < max_attempts:
                for pkg, ver in COMMONJS_FALLBACK.items():
                    if pkg in log_content:
                        try:
                            say(message_obj, f"🔄 {pkg}@{ver}")
                            subprocess.run(["npm", "install", f"{pkg}@{ver}", "--save"], cwd=cwd, check=False, timeout=300)
                            threading.Thread(target=run_js_script,
                                             args=(script_path, script_owner_id, user_folder, file_name, message_obj, attempt + 1),
                                             kwargs={'workdir': workdir}, daemon=True).start()
                        except Exception as e:
                            say(message_obj, f"❌ npm: {E(str(e))}", parse_mode='HTML')
                        return
            say(message_obj, f"❌ <code>{esc}</code>\n<pre>{E(log_content[-800:])}</pre>", parse_mode='HTML')
            return
        set_autostart(script_owner_id, file_name, 1)
        say(message_obj, f"✅ <code>{esc}</code> 🟨 PID {process.pid}", parse_mode='HTML')
    except Exception as e:
        if log_file and not log_file.closed:
            log_file.close()
        say(message_obj, f"❌ <code>{esc}</code>: {E(str(e))}", parse_mode='HTML')
        with bot_scripts_lock:
            bot_scripts.pop(script_key, None)


# ========== ZIP RUNNER ==========
def run_zip_project(file_path, owner_id, user_folder, file_name, message_obj):
    esc = E(file_name)
    try:
        pdir = get_project_dir(user_folder, file_name)
        if not os.path.isdir(pdir):
            ok, err = safe_extract_zip(file_path, pdir)
            if not ok:
                say(message_obj, f"❌ <code>{esc}</code>\n{E(err)}", parse_mode='HTML')
                return
        root = find_project_root(pdir)
        kind, entry, err = detect_project(root)
        if not kind:
            say(message_obj, f"❌ <code>{esc}</code>\n{E(err)}", parse_mode='HTML')
            return

        if kind == 'html':
            url = start_static_site(owner_id, file_name, file_path, message_obj.chat.id)
            if url:
                say(message_obj, f"✅ <code>{esc}</code> 🌐\n<code>{url}</code>", parse_mode='HTML')
            else:
                say(message_obj, f"❌ <code>{esc}</code> index.html မတွေ့ပါ", parse_mode='HTML')
            return

        if kind == 'py':
            req = os.path.join(root, 'requirements.txt')
            if os.path.isfile(req):
                say(message_obj, "📦 requirements.txt ...")
                try:
                    r = subprocess.run([sys.executable, '-m', 'pip', 'install', '-r', req, '--timeout', '60',
                                        '--retries', '3', '--break-system-packages'],
                                       capture_output=True, text=True, encoding='utf-8', errors='ignore',
                                       timeout=600, cwd=root)
                    if r.returncode != 0:
                        say(message_obj, f"⚠️ <pre>{E((r.stderr or r.stdout or '')[-1200:])}</pre>", parse_mode='HTML')
                except subprocess.TimeoutExpired:
                    say(message_obj, "⚠️ requirements ကြာလွန်းသည်")
            run_python_script(os.path.join(root, entry), owner_id, user_folder, file_name, message_obj,
                              workdir=root, patch=False)
        else:
            if not shutil.which("node") or not shutil.which("npm"):
                say(message_obj, "❌ Node.js / npm မရှိပါ")
                return
            if os.path.isfile(os.path.join(root, 'package.json')):
                say(message_obj, "📦 npm install ...")
                try:
                    r = subprocess.run(["npm", "install", "--no-audit", "--no-fund"], cwd=root,
                                       capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=600)
                    if r.returncode != 0:
                        say(message_obj, f"⚠️ <pre>{E((r.stderr or r.stdout or '')[-1200:])}</pre>", parse_mode='HTML')
                except subprocess.TimeoutExpired:
                    say(message_obj, "⚠️ npm install ကြာလွန်းသည်")
            run_js_script(os.path.join(root, entry), owner_id, user_folder, file_name, message_obj, workdir=root)
    except Exception as e:
        logger.error(f"ZIP run error: {e}", exc_info=True)
        say(message_obj, f"❌ <code>{esc}</code>: {E(str(e))}", parse_mode='HTML')


# ========== LAUNCHER ==========
def launch_file(user_id, file_name, file_path, message_obj):
    esc = E(file_name)
    if is_user_banned(user_id):
        return
    if not is_file_approved(user_id, file_name):
        say(message_obj, f"⏳ <code>{esc}</code> admin အတည်ပြုရန် လိုသည်", parse_mode='HTML')
        return
    if is_bot_running(user_id, file_name):
        say(message_obj, f"⚠️ <code>{esc}</code> လည်ပတ်နေပြီး", parse_mode='HTML')
        return
    user_folder = get_user_folder(user_id)
    ext = os.path.splitext(file_name)[1].lower()
    if ext == '.py':
        run_python_script(file_path, user_id, user_folder, file_name, message_obj)
    elif ext == '.js':
        run_js_script(file_path, user_id, user_folder, file_name, message_obj)
    elif ext in ('.html', '.htm'):
        url = start_static_site(user_id, file_name, file_path, message_obj.chat.id)
        if url:
            say(message_obj, f"✅ <code>{esc}</code> 🌐\n<code>{url}</code>", parse_mode='HTML')
        else:
            say(message_obj, f"❌ <code>{esc}</code>", parse_mode='HTML')
    elif ext == '.zip':
        run_zip_project(file_path, user_id, user_folder, file_name, message_obj)
    else:
        say(message_obj, "❌ မသိသော အမျိုးအစား")


def send_log_file(user_id, file_name, chat_id):
    log_path = get_log_path(get_user_folder(user_id), file_name)
    if os.path.exists(log_path):
        with open(log_path, 'rb') as f:
            bot.send_document(chat_id, f, caption=f"📋 {file_name}")
        return True
    return False

# ========== DB UTILS ==========
def save_user(user_id, username, first_name, last_name):
    conn.execute("""INSERT INTO users (user_id, username, first_name, last_name) VALUES (?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                    first_name=excluded.first_name, last_name=excluded.last_name""",
                 (user_id, username, first_name, last_name))
    conn.commit()


def save_user_file(user_id, file_name, file_type, file_path, approved=0):
    conn.execute("INSERT OR REPLACE INTO user_files (user_id, file_name, file_type, file_path, approved) VALUES (?,?,?,?,?)",
                 (user_id, file_name, file_type, file_path, approved))
    conn.commit()
    user_files[user_id] = [f for f in user_files.get(user_id, []) if f[0] != file_name]
    user_files[user_id].append((file_name, file_type, file_path, approved))


def remove_user_file_db(user_id, file_name):
    conn.execute("DELETE FROM user_files WHERE user_id=? AND file_name=?", (user_id, file_name))
    conn.commit()
    if user_id in user_files:
        user_files[user_id] = [f for f in user_files[user_id] if f[0] != file_name]


def add_active_user(user_id):
    active_users.add(user_id)
    conn.execute("INSERT OR IGNORE INTO active_users (user_id) VALUES (?)", (user_id,))
    conn.commit()


def update_file_limit(new_limit):
    global FREE_USER_LIMIT
    FREE_USER_LIMIT = new_limit
    conn.execute("INSERT OR REPLACE INTO bot_settings (setting_key, setting_value) VALUES ('free_user_limit',?)",
                 (str(new_limit),))
    conn.commit()


def update_force_join_status(enabled):
    global force_join_enabled
    force_join_enabled = enabled
    conn.execute("INSERT OR REPLACE INTO bot_settings (setting_key, setting_value) VALUES ('force_join_enabled',?)",
                 ('1' if enabled else '0',))
    conn.commit()


# ========== UI ==========
def safe_answer_callback(call, text="", show_alert=False):
    try:
        bot.answer_callback_query(call.id, text, show_alert=show_alert)
    except Exception as e:
        logger.warning(f"Callback answer ignored: {e}")


def edit_or_send(call, text, markup=None):
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              reply_markup=markup, parse_mode='HTML')
    except Exception as e:
        if 'not modified' not in str(e):
            bot.send_message(call.message.chat.id, text, reply_markup=markup, parse_mode='HTML')


def finish_message(call, text):
    try:
        if call.message.content_type == 'document':
            bot.edit_message_caption(text, call.message.chat.id, call.message.message_id,
                                     parse_mode='HTML', reply_markup=None)
        else:
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode='HTML')
    except Exception:
        pass


def limit_str(user_id):
    lim = get_user_file_limit(user_id)
    return "∞" if lim == float('inf') else str(int(lim))


def dashboard_text(user_id, name):
    st = get_system_stats()
    total = get_user_file_count(user_id)
    running = count_running(user_id)
    lines = [
        f"⚡ <b>{E(BOT_NAME)}</b>",
        "━━━━━━━━━━━━━━",
        f"👤 <b>{E(name or '')}</b> · {get_user_status(user_id)}",
    ]
    exp = get_premium_expiry_text(user_id)
    if exp:
        lines.append(exp)
    lines += [
        f"📁 {total}/{limit_str(user_id)}   🟢 {running}   🔴 {total - running}",
        f"🖥 CPU {st['cpu']}% · RAM {st['ram_percent']}%",
        f"⏰ {now_mmt().strftime('%Y-%m-%d %H:%M')} MMT",
    ]
    return "\n".join(lines)


def main_inline():
    m = types.InlineKeyboardMarkup(row_width=2)
    m.row(btn("📁 ဖိုင်များ", 'manage_files', style=PRIMARY), btn("📤 ဖိုင်တင်ရန်", 'menu_upload', style=SUCCESS))
    m.row(btn("✨ Premium", 'menu_upgrade', style=PRIMARY), btn("🔑 Key", 'redeem_key', style=SUCCESS))
    m.row(btn("🔄 Refresh", 'refresh_main'))
    return m


def create_main_menu_keyboard(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    buttons = ['📤 ဖိုင်တင်ရန်', '📁 ကျွန်ုပ်၏ဖိုင်များ', '🔑 Key ဖြည့်ရန်', '✨ အဆင့်မြှင့်ရန်',
               '👤 ကိုယ်ရေးအချက်အလက်', '📊 အခြေအနေ', '🔧 Module Install']
    if user_id in admin_ids:
        buttons.append('⚙️ အယ်မင်းအကန့်')
    for i in range(0, len(buttons), 2):
        markup.row(*buttons[i:i + 2])
    return markup


def create_admin_panel_keyboard(user_id=None):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    buttons = ['📊 စာရင်းအင်းများ', '👥 အသုံးပြုသူများ', '✨ Pro အသုံးပြုသူများ', '🔄 လည်ပတ်နေသည့်များ',
               '⏳ စောင့်ဆိုင်းဖိုင်များ', '📢 အသိပေးစာ', '🔑 Key ထုတ်ရန်', '🗑️ Key ဖျက်ရန်', '🔢 Key များ',
               '📈 အကန့်အသတ်', '💎 Premium စီမံရန်', '⚙️ ဆက်တင်များ', '🚫 Ban User', '✅ Unban User']
    if user_id == OWNER_ID:
        buttons = ['➕ အယ်မင်းထည့်ရန်', '➖ အယ်မင်းဖယ်ရှားရန်'] + buttons
    for i in range(0, len(buttons), 2):
        markup.row(*buttons[i:i + 2])
    markup.row('⬅️ နောက်သို့')
    return markup


def show_main_menu(message, user_id, first_name=None):
    name = first_name or getattr(getattr(message, 'from_user', None), 'first_name', '') or ''
    bot.send_message(message.chat.id, "🏠", reply_markup=create_main_menu_keyboard(user_id))
    bot.send_message(message.chat.id, dashboard_text(user_id, name), reply_markup=main_inline(), parse_mode='HTML')


def create_manage_files_keyboard(user_id):
    m = types.InlineKeyboardMarkup(row_width=1)
    for fn, ft, fp, ap in user_files.get(user_id, []):
        if not ap:
            emoji, st = "⏳", PRIMARY
        elif is_bot_running(user_id, fn):
            emoji, st = "🟢", SUCCESS
        else:
            emoji, st = "🔴", DANGER
        m.add(btn(f"{emoji} {file_icon(fn)} {fn}", f'file_{user_id}_{fn}', style=st))
    m.add(btn("⬅️ နောက်သို့", 'back_to_main'))
    return m


def build_files_text(user_id):
    return "📁 <b>ဖိုင်များ</b>\n⏳ စောင့်ဆိုင်း · 🟢 run · 🔴 ရပ်"


def create_file_management_buttons(user_id, file_name, approved, is_running):
    m = types.InlineKeyboardMarkup(row_width=2)
    if approved:
        if is_running:
            m.row(btn("⏸️ ရပ်ရန်", f'stop_{user_id}_{file_name}', style=DANGER),
                  btn("🔄 Restart", f'restart_{user_id}_{file_name}', style=PRIMARY))
        else:
            m.row(btn("▶️ စတင်ရန်", f'start_{user_id}_{file_name}', style=SUCCESS))
        m.row(btn("📋 Log", f'logs_{user_id}_{file_name}', style=PRIMARY),
              btn("📥 Download", f'download_{user_id}_{file_name}', style=PRIMARY))
        if is_running and has_public_url() and file_name.lower().endswith(('.html', '.htm', '.zip')):
            m.row(btn("🌐 ဖွင့်ကြည့်ရန်", url=f"{get_public_base_url()}/site/{user_id}/{file_name}/", style=SUCCESS))
    m.row(btn("🗑️ ဖျက်ရန်", f'delete_{user_id}_{file_name}', style=DANGER))
    m.add(btn("⬅️ နောက်သို့", 'manage_files'))
    return m


def render_file_view(call, uid, file_name):
    entry = get_file_entry(uid, file_name)
    if not entry:
        edit_or_send(call, "📭", None)
        return
    approved = entry[3]
    running = is_bot_running(uid, file_name)
    status = "⏳ အတည်ပြုရန် စောင့်ဆိုင်းနေသည်" if not approved else ("🟢 လည်ပတ်နေသည်" if running else "🔴 ရပ်ထားသည်")
    text = f"{file_icon(file_name)} <b>{E(file_name)}</b>\n{status}"
    if running:
        with bot_scripts_lock:
            info = bot_scripts.get(f"{uid}_{file_name}")
        if info and info.get('type') == 'html':
            text += f"\n🌐 <code>{get_public_base_url()}/site/{uid}/{E(file_name)}/</code>"
        elif info and info.get('process'):
            up = now_mmt() - info['start_time']
            text += f"\n⏱ {up.days}d {up.seconds // 3600}h {(up.seconds % 3600) // 60}m · PID {info['process'].pid}"
    edit_or_send(call, text, create_file_management_buttons(uid, file_name, approved, running))


# ========== COMMANDS ==========
@bot.message_handler(commands=['start', 'help'])
def command_send_welcome(message):
    user_id = message.from_user.id
    if is_user_banned(user_id):
        bot.send_message(message.chat.id, "🚫 Ban ခံထားရသည်")
        return
    if bot_locked and user_id not in admin_ids:
        bot.send_message(message.chat.id, "🔒 ပြုပြင်နေသည်")
        return
    save_user(user_id, message.from_user.username, message.from_user.first_name, message.from_user.last_name)
    add_active_user(user_id)
    if check_force_join_and_access(user_id):
        show_main_menu(message, user_id)
        return
    bot.send_message(message.chat.id, create_force_join_message(), reply_markup=create_force_join_keyboard(),
                     parse_mode='HTML')


def gate(message_or_call_user_id, chat_id):
    uid = message_or_call_user_id
    if is_user_banned(uid):
        bot.send_message(chat_id, "🚫 Ban ခံထားရသည်")
        return False
    if bot_locked and uid not in admin_ids:
        bot.send_message(chat_id, "🔒 ပြုပြင်နေသည်")
        return False
    if not check_force_join_and_access(uid):
        bot.send_message(chat_id, create_force_join_message(), reply_markup=create_force_join_keyboard(),
                         parse_mode='HTML')
        return False
    return True


# ========== UPLOAD ==========
@bot.message_handler(content_types=['document'])
def handle_document(message):
    user_id = message.from_user.id
    if not gate(user_id, message.chat.id):
        return

    doc = message.document
    orig_name = doc.file_name or 'file'
    file_ext = os.path.splitext(orig_name)[1].lower()
    if file_ext not in SUPPORTED_EXTENSIONS:
        bot.reply_to(message, "❌ <code>.py</code> <code>.js</code> <code>.html</code> <code>.zip</code> သာ", parse_mode='HTML')
        return
    if doc.file_size and doc.file_size > MAX_UPLOAD_SIZE:
        bot.reply_to(message, f"❌ အများဆုံး {MAX_UPLOAD_SIZE >> 20}MB")
        return

    file_name = sanitize_filename(orig_name)
    already_exists = get_file_entry(user_id, file_name) is not None
    file_limit = get_user_file_limit(user_id)
    if not already_exists and file_limit != float('inf') and get_user_file_count(user_id) >= file_limit:
        bot.reply_to(message, f"❌ ဖိုင်အကန့်အသတ် {int(file_limit)}")
        return

    user_folder = get_user_folder(user_id)
    tmp_path = os.path.join(user_folder, f".tmp_{file_name}")
    tmp_project = get_project_dir(user_folder, file_name) + '.tmp'
    try:
        bot.reply_to(message, "🔍")
        file_info = bot.get_file(doc.file_id)
        downloaded = bot.download_file(file_info.file_path)
        if len(downloaded) > MAX_UPLOAD_SIZE:
            bot.reply_to(message, "❌ ဖိုင်ကြီးလွန်းသည်")
            return
        os.makedirs(os.path.dirname(tmp_project), exist_ok=True)
        with open(tmp_path, 'wb') as f:
            f.write(downloaded)

        ok, detail = validate_upload(tmp_path, file_ext, tmp_project)
        if not ok:
            try:
                os.remove(tmp_path)
            except Exception:
                pass
            shutil.rmtree(tmp_project, ignore_errors=True)
            bot.reply_to(message, f"❌ <code>{E(file_name)}</code>\n<pre>{E(detail[-900:])}</pre>", parse_mode='HTML')
            return

        stop_script(f"{user_id}_{file_name}")
        file_path = os.path.join(user_folder, file_name)
        os.replace(tmp_path, file_path)
        if file_ext == '.zip':
            final_project = get_project_dir(user_folder, file_name)
            shutil.rmtree(final_project, ignore_errors=True)
            os.replace(tmp_project, final_project)
        file_type = SUPPORTED_EXTENSIONS.get(file_ext, '?')

        if user_id in admin_ids or is_premium_user(user_id):
            save_user_file(user_id, file_name, file_type, file_path, approved=1)
            bot.reply_to(message, f"✅ <code>{E(file_name)}</code>\n{E(detail)}", parse_mode='HTML')
        else:
            save_user_file(user_id, file_name, file_type, file_path, approved=0)
            bot.reply_to(message, f"⏳ <code>{E(file_name)}</code>\n{E(detail)}\nAdmin အတည်ပြုရန် စောင့်ပါ", parse_mode='HTML')
            send_approval_request_to_admins(user_id, file_name, file_path, detail)
    except Exception as e:
        logger.error(f"File upload error: {e}", exc_info=True)
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        shutil.rmtree(tmp_project, ignore_errors=True)
        bot.reply_to(message, f"❌ {E(str(e))}", parse_mode='HTML')


# ========== APPROVAL ==========
def approval_markup(user_id, file_name):
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(btn("✅ Approve", f'approve_{user_id}_{file_name}', style=SUCCESS),
          btn("❌ Reject", f'reject_{user_id}_{file_name}', style=DANGER))
    return m


def send_approval_request_to_admins(user_id, file_name, file_path, detail=''):
    caption = f"📤 <code>{user_id}</code>\n📄 <code>{E(file_name)}</code>\n🔍 {E(detail)}"
    sent = []
    for admin_id in list(admin_ids):
        try:
            with open(file_path, 'rb') as f:
                msg = bot.send_document(admin_id, f, caption=caption, reply_markup=approval_markup(user_id, file_name),
                                        parse_mode='HTML')
            sent.append((admin_id, msg.message_id))
        except Exception as e:
            logger.error(f"Approval request to {admin_id} failed: {e}")
    if sent:
        approval_messages[(user_id, file_name)] = sent


def clear_approval_messages(user_id, file_name):
    approval_messages.pop((user_id, file_name), None)


def notify_user_approval(user_id, file_name, approved):
    try:
        text = (f"✅ <code>{E(file_name)}</code> အတည်ပြုပြီး" if approved
                else f"❌ <code>{E(file_name)}</code> ငြင်းပယ်ခံရသည်")
        bot.send_message(user_id, text, parse_mode='HTML')
    except Exception as e:
        logger.error(f"Notify {user_id} failed: {e}")


def edit_approval_messages(user_id, file_name, approved):
    text = (f"✅ <b>အတည်ပြုပြီး</b> · <code>{E(file_name)}</code> · {user_id}" if approved
            else f"❌ <b>ငြင်းပယ်ပြီး</b> · <code>{E(file_name)}</code> · {user_id}")
    for chat_id, msg_id in approval_messages.pop((user_id, file_name), []):
        try:
            bot.edit_message_caption(text, chat_id, msg_id, parse_mode='HTML', reply_markup=None)
        except Exception:
            pass
    return text


def handle_approve_file(call):
    if call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return
    try:
        uid, file_name = parse_callback_data(call.data, 'approve_')
        if uid is None:
            safe_answer_callback(call, "❌", show_alert=True)
            return
        entry = get_file_entry(uid, file_name)
        if not entry:
            safe_answer_callback(call, "❌ ဖိုင်မတွေ့တော့ပါ", show_alert=True)
            finish_message(call, f"❌ <code>{E(file_name)}</code>")
            return
        if entry[3]:
            safe_answer_callback(call, "✅ အတည်ပြုပြီးသား")
            finish_message(call, f"✅ <b>အတည်ပြုပြီး</b> · <code>{E(file_name)}</code> · {uid}")
            return
        conn.execute("UPDATE user_files SET approved=1 WHERE user_id=? AND file_name=?", (uid, file_name))
        conn.commit()
        user_files[uid] = [(a, b, c, 1) if a == file_name else (a, b, c, d) for a, b, c, d in user_files[uid]]
        notify_user_approval(uid, file_name, True)
        safe_answer_callback(call, "✅")
        finish_message(call, edit_approval_messages(uid, file_name, True))
    except Exception as e:
        logger.error(f"Approve error: {e}")
        safe_answer_callback(call, f"❌ {e}"[:190])


def handle_reject_file(call):
    if call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return
    try:
        uid, file_name = parse_callback_data(call.data, 'reject_')
        if uid is None:
            safe_answer_callback(call, "❌", show_alert=True)
            return
        entry = get_file_entry(uid, file_name)
        if not entry:
            safe_answer_callback(call, "❌ ဖိုင်မတွေ့တော့ပါ", show_alert=True)
            finish_message(call, f"❌ <code>{E(file_name)}</code>")
            return
        remove_file_artifacts(uid, file_name, entry[2])
        remove_user_file_db(uid, file_name)
        notify_user_approval(uid, file_name, False)
        safe_answer_callback(call, "❌")
        finish_message(call, edit_approval_messages(uid, file_name, False))
    except Exception as e:
        logger.error(f"Reject error: {e}")
        safe_answer_callback(call, f"❌ {e}"[:190])


def handle_pending_files(message):
    pend = [(u, f) for u, fl in user_files.items() for (f, t, p, a) in fl if not a]
    if not pend:
        bot.send_message(message.chat.id, "📭")
        return
    for u, f in pend[:15]:
        bot.send_message(message.chat.id, f"⏳ <code>{u}</code> · <code>{E(f)}</code>",
                         reply_markup=approval_markup(u, f), parse_mode='HTML')
    if len(pend) > 15:
        bot.send_message(message.chat.id, f"... +{len(pend) - 15}")


# ========== TEXT MESSAGES ==========
@bot.message_handler(func=lambda message: True)
def handle_text_messages(message):
    user_id = message.from_user.id
    if not gate(user_id, message.chat.id):
        return
    text = message.text or ''
    adm = user_id in admin_ids
    cid = message.chat.id

    if text == '📤 ဖိုင်တင်ရန်':
        bot.send_message(cid, "📤 <code>.py</code> <code>.js</code> <code>.html</code> <code>.zip</code>", parse_mode='HTML')
    elif text == '📁 ကျွန်ုပ်၏ဖိုင်များ':
        handle_manage_files(message)
    elif text == '🔑 Key ဖြည့်ရန်':
        msg = bot.send_message(cid, "🔑 ZWEMO-XXXXX")
        bot.register_next_step_handler(msg, process_redeem_key)
    elif text == '✨ အဆင့်မြှင့်ရန်':
        handle_upgrade(message)
    elif text == '👤 ကိုယ်ရေးအချက်အလက်':
        handle_my_info(message)
    elif text == '📊 အခြေအနေ':
        bot.send_message(cid, dashboard_text(user_id, message.from_user.first_name), reply_markup=main_inline(),
                         parse_mode='HTML')
    elif text == '🔧 Module Install':
        msg = bot.send_message(cid, "📦 pip module")
        bot.register_next_step_handler(msg, process_manual_module_install)
    elif text == '⬅️ နောက်သို့':
        show_main_menu(message, user_id)
    elif adm and text == '⚙️ အယ်မင်းအကန့်':
        handle_admin_panel(message)
    elif adm and text == '📊 စာရင်းအင်းများ':
        handle_stats(message)
    elif adm and text == '👥 အသုံးပြုသူများ':
        handle_all_users(message)
    elif adm and text == '✨ Pro အသုံးပြုသူများ':
        handle_premium_users(message)
    elif adm and text == '🔄 လည်ပတ်နေသည့်များ':
        handle_running_scripts(message)
    elif adm and text == '⏳ စောင့်ဆိုင်းဖိုင်များ':
        handle_pending_files(message)
    elif adm and text == '📢 အသိပေးစာ':
        msg = bot.send_message(cid, "📢")
        bot.register_next_step_handler(msg, process_broadcast)
    elif adm and text == '🔑 Key ထုတ်ရန်':
        msg = bot.send_message(cid, "📅 ရက် (-1=တစ်သက်တာ, 1-365)")
        bot.register_next_step_handler(msg, process_key_days)
    elif adm and text == '🗑️ Key ဖျက်ရန်':
        handle_delete_key(message)
    elif adm and text == '🔢 Key များ':
        handle_list_keys(message)
    elif adm and text == '📈 အကန့်အသတ်':
        msg = bot.send_message(cid, f"📈 {FREE_USER_LIMIT}\n(1-100)")
        bot.register_next_step_handler(msg, process_set_limit)
    elif adm and text == '💎 Premium စီမံရန်':
        handle_premium_plan_management(message)
    elif adm and text == '⚙️ ဆက်တင်များ':
        handle_settings(message, user_id)
    elif user_id == OWNER_ID and text == '➕ အယ်မင်းထည့်ရန်':
        msg = bot.send_message(cid, "👤 User ID")
        bot.register_next_step_handler(msg, process_add_admin)
    elif user_id == OWNER_ID and text == '➖ အယ်မင်းဖယ်ရှားရန်':
        msg = bot.send_message(cid, "👤 User ID")
        bot.register_next_step_handler(msg, process_remove_admin)
    elif adm and text == '🚫 Ban User':
        msg = bot.send_message(cid, "🚫 User ID")
        bot.register_next_step_handler(msg, process_ban_user)
    elif adm and text == '✅ Unban User':
        msg = bot.send_message(cid, "✅ User ID")
        bot.register_next_step_handler(msg, process_unban_user)


PIP_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,_-]+\])?([=<>!~]=?[A-Za-z0-9.*]+)?')


def process_manual_module_install(message):
    name = (message.text or '').strip()
    if not name or not PIP_NAME_RE.fullmatch(name):
        bot.reply_to(message, "❌ requests / requests==2.31.0")
        return
    threading.Thread(target=attempt_install_pip, args=(name, message), daemon=True).start()


def handle_admin_panel(message, uid=None):
    uid = uid or message.from_user.id
    if uid in admin_ids:
        bot.send_message(message.chat.id, "⚙️ <b>Admin</b>", reply_markup=create_admin_panel_keyboard(uid),
                         parse_mode='HTML')


# ========== ADMIN ==========
def _int_or_none(message):
    try:
        return int((message.text or '').strip())
    except Exception:
        return None


def process_add_admin(message):
    n = _int_or_none(message)
    if n is None:
        bot.send_message(message.chat.id, "❌ User ID")
        return
    if n in admin_ids:
        bot.send_message(message.chat.id, "⚠️ admin ဖြစ်ပြီးသား")
        return
    admin_ids.add(n)
    conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (n,))
    conn.commit()
    bot.send_message(message.chat.id, f"✅ <code>{n}</code>", parse_mode='HTML')


def process_remove_admin(message):
    n = _int_or_none(message)
    if n is None:
        bot.send_message(message.chat.id, "❌ User ID")
        return
    if n in (OWNER_ID, ADMIN_ID) or n not in admin_ids:
        bot.send_message(message.chat.id, "❌")
        return
    admin_ids.discard(n)
    conn.execute("DELETE FROM admins WHERE user_id=?", (n,))
    conn.commit()
    bot.send_message(message.chat.id, f"✅ <code>{n}</code>", parse_mode='HTML')


def process_ban_user(message):
    n = _int_or_none(message)
    if n is None:
        bot.send_message(message.chat.id, "❌ User ID")
        return
    bot.send_message(message.chat.id, ban_user(n)[1], parse_mode='HTML')


def process_unban_user(message):
    n = _int_or_none(message)
    if n is None:
        bot.send_message(message.chat.id, "❌ User ID")
        return
    bot.send_message(message.chat.id, unban_user(n)[1], parse_mode='HTML')


def process_key_days(message):
    days = _int_or_none(message)
    if days is None or days < -1 or days == 0 or days > 365:
        bot.send_message(message.chat.id, "❌ -1 / 1-365")
        return
    msg = bot.send_message(message.chat.id, "📁 ဖိုင်ကန့်သတ် (0=∞)")
    bot.register_next_step_handler(msg, process_key_file_limit, days)


def process_key_file_limit(message, days):
    t = (message.text or '').strip().lower()
    fl = 0 if t in ('unlimited', '∞') else _int_or_none(message)
    if fl is None or fl < 0:
        bot.send_message(message.chat.id, "❌ 0 / 1+")
        return
    key = generate_subscription_key(days, fl)
    bot.send_message(message.chat.id,
                     f"🔑 <code>{key}</code>\n📅 {'တစ်သက်တာ' if days == -1 else str(days) + ' ရက်'} · 📁 {'∞' if fl == 0 else fl}",
                     parse_mode='HTML')


def key_line(k):
    lim = "∞" if k['file_limit'] == 0 else str(k['file_limit'])
    d = "တစ်သက်တာ" if k['days_valid'] == -1 else f"{k['days_valid']}ရက်"
    return f"• <code>{k['key_value']}</code> · {d} · {k['used_count']}/{k['max_uses']} · 📁{lim}\n"


def handle_delete_key(message):
    keys = get_all_subscription_keys()
    if not keys:
        bot.send_message(message.chat.id, "📭")
        return
    bot.send_message(message.chat.id, "🗑️\n\n" + "".join(key_line(k) for k in keys), parse_mode='HTML')
    msg = bot.send_message(message.chat.id, "🔑")
    bot.register_next_step_handler(msg, process_delete_key)


def process_delete_key(message):
    key = (message.text or '').strip().upper()
    delete_subscription_key(key)
    bot.send_message(message.chat.id, f"✅ <code>{E(key)}</code>", parse_mode='HTML')


def handle_list_keys(message):
    keys = get_all_subscription_keys()
    if not keys:
        bot.send_message(message.chat.id, "📭")
        return
    bot.send_message(message.chat.id, "🔢\n\n" + "".join(key_line(k) for k in keys), parse_mode='HTML')


def process_set_limit(message):
    n = _int_or_none(message)
    if n is None or not 1 <= n <= 100:
        bot.send_message(message.chat.id, "❌ 1-100")
        return
    update_file_limit(n)
    bot.send_message(message.chat.id, f"✅ {n}")


def settings_markup(uid):
    m = types.InlineKeyboardMarkup(row_width=1)
    if uid == OWNER_ID:
        m.add(btn("🔓 ဖွင့်ရန်", 'unlock_bot', style=SUCCESS) if bot_locked else btn("🔒 သော့ခတ်ရန်", 'lock_bot', style=DANGER))
        m.add(btn("❌ Force Join ပိတ်", 'disable_force_join', style=DANGER) if force_join_enabled
              else btn("✅ Force Join ဖွင့်", 'enable_force_join', style=SUCCESS))
    return m


def settings_text():
    st = get_system_stats()
    return (f"⚙️ <b>ဆက်တင်</b>\n\n"
            f"🔒 {'သော့ခတ်' if bot_locked else 'ဖွင့်'}\n"
            f"🔰 Force Join {'✅' if force_join_enabled else '❌'}\n"
            f"📁 Free {FREE_USER_LIMIT}\n"
            f"🌐 {get_public_base_url()}\n"
            f"🖥 CPU {st['cpu']}% · RAM {st['ram_percent']}% ({st['ram_used']}/{st['ram_total']}MB)")


def handle_settings(message, uid=None):
    uid = uid or message.from_user.id
    bot.send_message(message.chat.id, settings_text(), reply_markup=settings_markup(uid), parse_mode='HTML')


def handle_running_scripts(message):
    with bot_scripts_lock:
        scripts = dict(bot_scripts)
    if not scripts:
        bot.send_message(message.chat.id, "📭")
        return
    text = "🔄 <b>Running</b>\n\n"
    for key, info in scripts.items():
        proc = info.get('process')
        pid = proc.pid if proc else 'web'
        lang = {'py': '🐍', 'js': '🟨', 'html': '🌐'}.get(info.get('type'), '📄')
        text += f"{lang} <code>{E(info['file_name'])}</code> · <code>{info['script_owner_id']}</code> · {pid}\n"
    bot.send_message(message.chat.id, text, parse_mode='HTML')


def handle_premium_plan_management(message):
    plans = get_all_premium_plans()
    text = "💎 <b>Premium Plans</b>\n\n"
    for p in plans:
        d = "တစ်သက်တာ" if p['days'] == -1 else f"{p['days']} ရက်"
        text += f"{p['id']}. {E(str(p['name']))} · {d} · {p['price']}Ks · 📁{'∞' if p['file_limit'] == 0 else p['file_limit']}\n"
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(btn("➕ ထည့်ရန်", 'add_premium_plan', style=SUCCESS), btn("➖ ဖျက်ရန်", 'delete_premium_plan', style=DANGER))
    m.add(btn("⬅️ နောက်သို့", 'admin_back'))
    bot.send_message(message.chat.id, text, reply_markup=m, parse_mode='HTML')


@bot.callback_query_handler(func=lambda call: call.data == 'add_premium_plan')
def callback_add_premium_plan(call):
    if call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return
    safe_answer_callback(call)
    msg = bot.send_message(call.message.chat.id, "💎 Plan အမည်")
    bot.register_next_step_handler(msg, process_plan_name)


def process_plan_name(message):
    name = (message.text or '').strip()
    if not name:
        bot.send_message(message.chat.id, "❌")
        return
    msg = bot.send_message(message.chat.id, "📅 ရက် (-1=တစ်သက်တာ)")
    bot.register_next_step_handler(msg, process_plan_days, name)


def process_plan_days(message, name):
    days = _int_or_none(message)
    if days is None or days == 0 or days < -1:
        bot.send_message(message.chat.id, "❌ -1 / 1+")
        return
    msg = bot.send_message(message.chat.id, "💰 စျေးနှုန်း (ကျပ်)")
    bot.register_next_step_handler(msg, process_plan_price, name, days)


def process_plan_price(message, name, days):
    price = _int_or_none(message)
    if price is None or price < 0:
        bot.send_message(message.chat.id, "❌ ဂဏန်း")
        return
    msg = bot.send_message(message.chat.id, "📁 ဖိုင်ကန့်သတ် (0=∞)")
    bot.register_next_step_handler(msg, process_plan_filelimit, name, days, price)


def process_plan_filelimit(message, name, days, price):
    fl = _int_or_none(message)
    if fl is None or fl < 0:
        bot.send_message(message.chat.id, "❌ 0 / 1+")
        return
    add_premium_plan(name, days, price, fl)
    bot.send_message(message.chat.id, f"✅ {E(name)}", parse_mode='HTML')


@bot.callback_query_handler(func=lambda call: call.data == 'delete_premium_plan')
def callback_delete_premium_plan(call):
    if call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return
    plans = get_all_premium_plans()
    if not plans:
        safe_answer_callback(call, "📭", show_alert=True)
        return
    safe_answer_callback(call)
    msg = bot.send_message(call.message.chat.id, "🔢 Plan ID")
    bot.register_next_step_handler(msg, process_delete_plan_id)


def process_delete_plan_id(message):
    n = _int_or_none(message)
    if n is None:
        bot.send_message(message.chat.id, "❌ Plan ID")
        return
    delete_premium_plan(n)
    bot.send_message(message.chat.id, f"✅ {n}")


# ========== USER INFO ==========
def get_bot_statistics():
    with bot_scripts_lock:
        active = len(bot_scripts)
    return {'total_users': len(active_users), 'total_files': sum(len(f) for f in user_files.values()),
            'active_files': active, 'premium_users': sum(1 for u in active_users if is_premium_user(u))}


def handle_stats(message):
    s = get_bot_statistics()
    st = get_system_stats()
    bot.send_message(message.chat.id,
                     f"📊 <b>စာရင်းအင်း</b>\n\n👥 {s['total_users']}  ✨ {s['premium_users']}\n"
                     f"📁 {s['total_files']}  🟢 {s['active_files']}\n"
                     f"🖥 CPU {st['cpu']}% · RAM {st['ram_percent']}% ({st['ram_used']}/{st['ram_total']}MB)\n"
                     f"⏰ {now_mmt().strftime('%Y-%m-%d %H:%M:%S')} MMT", parse_mode='HTML')


def handle_all_users(message):
    rows = conn.execute("SELECT user_id, username, first_name, banned FROM users").fetchall()
    if not rows:
        bot.send_message(message.chat.id, "📭")
        return
    text = f"👥 <b>{len(rows)}</b>\n\n"
    for uid, username, first_name, banned in rows[:50]:
        mark = "✨" if is_premium_user(uid) else "🎯"
        uname = f"@{E(username)}" if username else "-"
        text += f"{mark} {E(first_name or '?')} ({uname}) <code>{uid}</code>{' 🚫' if banned else ''}\n"
    if len(rows) > 50:
        text += f"\n+{len(rows) - 50}"
    bot.send_message(message.chat.id, text, parse_mode='HTML')


def handle_premium_users(message):
    lines = []
    for uid in list(active_users):
        if is_premium_user(uid):
            try:
                c = bot.get_chat(uid)
                lines.append(f"• {E(c.first_name or '')} (@{E(c.username or '-')}) <code>{uid}</code>")
            except Exception:
                lines.append(f"• <code>{uid}</code>")
    bot.send_message(message.chat.id, ("✨ <b>Premium</b>\n\n" + "\n".join(lines)) if lines else "📭", parse_mode='HTML')


def process_broadcast(message):
    text = message.text or ''
    if not text:
        bot.send_message(message.chat.id, "❌")
        return
    broadcast_messages[message.message_id] = text
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(btn("✅ ပို့ရန်", f'confirm_broadcast_{message.message_id}', style=SUCCESS),
          btn("❌ ပယ်ဖျက်", 'cancel_broadcast', style=DANGER))
    bot.send_message(message.chat.id, f"📢\n\n{E(text)}", reply_markup=m, parse_mode='HTML')


def handle_confirm_broadcast(call):
    if call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return
    try:
        msg_id = int(call.data.split('_')[-1])
        text = broadcast_messages.pop(msg_id, "")
        if not text:
            safe_answer_callback(call, "❌")
            return
        safe_answer_callback(call, "📢")
        sent = failed = 0
        for uid in list(active_users):
            if is_user_banned(uid):
                continue
            try:
                try:
                    bot.send_message(uid, text, parse_mode='HTML')
                except Exception:
                    bot.send_message(uid, text)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)
        edit_or_send(call, f"📢 ✅ {sent}  ❌ {failed}")
    except Exception as e:
        safe_answer_callback(call, f"❌ {e}"[:190])


def handle_upgrade(message):
    plans = get_all_premium_plans()
    if not plans:
        bot.send_message(message.chat.id, f"💎 {ADMIN_USERNAME}")
        return
    text = "💎 <b>Premium</b>\n\n"
    for p in plans:
        d = "တစ်သက်တာ" if p['days'] == -1 else f"{p['days']} ရက်"
        text += f"• <b>{E(str(p['name']))}</b> · {p['price']}Ks · {d} · 📁{'∞' if p['file_limit'] == 0 else p['file_limit']}\n"
    text += f"\n💳 KPAY · WAVE"
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(btn("💳 ဆက်သွယ်ရန်", url=f"https://t.me/{ADMIN_USERNAME.lstrip('@')}", style=PRIMARY))
    m.add(btn("🔑 Key ရှိပြီးသား", 'redeem_key', style=SUCCESS))
    bot.send_message(message.chat.id, text, reply_markup=m, parse_mode='HTML')


def handle_my_info(message):
    uid = message.from_user.id
    total = get_user_file_count(uid)
    running = count_running(uid)
    st = get_system_stats()
    text = (f"👤 <b>{E(message.from_user.first_name or '')}</b>\n"
            f"🆔 <code>{uid}</code>\n📊 {get_user_status(uid)}\n")
    exp = get_premium_expiry_text(uid)
    if exp:
        text += exp + "\n"
    text += f"📁 {total}/{limit_str(uid)}  🟢 {running}  🔴 {total - running}\n🖥 CPU {st['cpu']}% · RAM {st['ram_percent']}%"
    m = types.InlineKeyboardMarkup()
    m.add(btn("📁 ဖိုင်များ", 'manage_files', style=PRIMARY))
    bot.send_message(message.chat.id, text, reply_markup=m, parse_mode='HTML')


def handle_manage_files(message):
    uid = message.from_user.id
    if not user_files.get(uid):
        bot.send_message(message.chat.id, "📭")
        return
    bot.send_message(message.chat.id, build_files_text(uid), reply_markup=create_manage_files_keyboard(uid),
                     parse_mode='HTML')


def process_redeem_key(message):
    key = (message.text or '').strip().upper()
    if not key.startswith(('ZWEMO-', 'ZAMPO-')):
        bot.reply_to(message, "❌ <code>ZWEMO-XXXXX</code>", parse_mode='HTML')
        return
    bot.reply_to(message, redeem_subscription_key(key, message.from_user.id)[1], parse_mode='HTML')


# ========== CALLBACKS ==========
def parse_callback_data(data, prefix):
    try:
        rest = data[len(prefix):]
        pos = rest.index('_')
        return int(rest[:pos]), rest[pos + 1:]
    except Exception:
        return None, None


def authorized(call, uid):
    if uid is None:
        safe_answer_callback(call, "❌", show_alert=True)
        return False
    if call.from_user.id != uid and call.from_user.id not in admin_ids:
        safe_answer_callback(call, "❌", show_alert=True)
        return False
    return True


def handle_manage_files_callback(call):
    uid = call.from_user.id
    if not user_files.get(uid):
        safe_answer_callback(call, "📭", show_alert=True)
        return
    safe_answer_callback(call)
    edit_or_send(call, build_files_text(uid), create_manage_files_keyboard(uid))


def handle_file_click(call):
    uid, file_name = parse_callback_data(call.data, 'file_')
    if not authorized(call, uid):
        return
    if not get_file_entry(uid, file_name):
        safe_answer_callback(call, "❌ ဖိုင်မတွေ့ပါ", show_alert=True)
        return
    safe_answer_callback(call)
    render_file_view(call, uid, file_name)


def handle_start_file(call, restart=False):
    uid, file_name = parse_callback_data(call.data, 'restart_' if restart else 'start_')
    if not authorized(call, uid):
        return
    entry = get_file_entry(uid, file_name)
    if not entry or not is_file_approved(uid, file_name):
        safe_answer_callback(call, "⏳ အတည်ပြုမရသေးပါ", show_alert=True)
        return
    if not entry[2] or not os.path.exists(entry[2]):
        safe_answer_callback(call, "❌ မတွေ့ပါ", show_alert=True)
        return
    safe_answer_callback(call, "🔄" if restart else "🚀")

    def job():
        if restart:
            stop_script(f"{uid}_{file_name}")
            time.sleep(1)
        launch_file(uid, file_name, entry[2], call.message)
        render_file_view(call, uid, file_name)

    threading.Thread(target=job, daemon=True).start()


def handle_stop_file(call):
    uid, file_name = parse_callback_data(call.data, 'stop_')
    if not authorized(call, uid):
        return
    stop_script(f"{uid}_{file_name}")
    safe_answer_callback(call, "⏸️")
    render_file_view(call, uid, file_name)


def handle_delete_file_callback(call):
    uid, file_name = parse_callback_data(call.data, 'delete_')
    if not authorized(call, uid):
        return
    safe_answer_callback(call)
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(btn("🗑️ ဖျက်မည်", f'confirmdel_{uid}_{file_name}', style=DANGER),
          btn("↩️ မဖျက်တော့ပါ", f'file_{uid}_{file_name}', style=PRIMARY))
    edit_or_send(call, f"⚠️ <code>{E(file_name)}</code>", m)


def handle_confirm_delete(call):
    uid, file_name = parse_callback_data(call.data, 'confirmdel_')
    if not authorized(call, uid):
        return
    entry = get_file_entry(uid, file_name)
    remove_file_artifacts(uid, file_name, entry[2] if entry else None)
    remove_user_file_db(uid, file_name)
    clear_approval_messages(uid, file_name)
    safe_answer_callback(call, "🗑️")
    if user_files.get(uid):
        edit_or_send(call, build_files_text(uid), create_manage_files_keyboard(uid))
    else:
        edit_or_send(call, "📭", None)


def handle_logs_callback(call):
    uid, file_name = parse_callback_data(call.data, 'logs_')
    if not authorized(call, uid):
        return
    if send_log_file(uid, file_name, call.message.chat.id):
        safe_answer_callback(call, "📋")
    else:
        safe_answer_callback(call, "📭 Log မရှိပါ", show_alert=True)


def handle_download_callback(call):
    uid, file_name = parse_callback_data(call.data, 'download_')
    if not authorized(call, uid):
        return
    entry = get_file_entry(uid, file_name)
    if not entry or not entry[2] or not os.path.exists(entry[2]):
        safe_answer_callback(call, "❌ ဖိုင်မတွေ့ပါ", show_alert=True)
        return
    with open(entry[2], 'rb') as f:
        bot.send_document(call.message.chat.id, f, caption=f"📥 {file_name}")
    safe_answer_callback(call, "📥")


def refresh_dashboard(call):
    safe_answer_callback(call)
    edit_or_send(call, dashboard_text(call.from_user.id, call.from_user.first_name), main_inline())


@bot.callback_query_handler(func=lambda call: call.data not in ('add_premium_plan', 'delete_premium_plan'))
def handle_callbacks(call):
    global bot_locked
    user_id = call.from_user.id
    data = call.data or ''
    if is_user_banned(user_id):
        safe_answer_callback(call, "🚫", show_alert=True)
        return

    if data == 'check_membership':
        if user_id in admin_ids or verify_membership(user_id):
            safe_answer_callback(call, "✅")
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            show_main_menu(call.message, user_id, call.from_user.first_name)
        else:
            safe_answer_callback(call, "❌ Channel ကို အရင် Join ပါ", show_alert=True)
        return

    if not check_force_join_and_access(user_id):
        safe_answer_callback(call, "📣 Channel Join ပါ", show_alert=True)
        return
    if bot_locked and user_id not in admin_ids:
        safe_answer_callback(call, "🔒", show_alert=True)
        return

    if data == 'no_files':
        safe_answer_callback(call)
    elif data == 'manage_files':
        handle_manage_files_callback(call)
    elif data in ('back_to_main', 'refresh_main'):
        refresh_dashboard(call)
    elif data == 'menu_upload':
        safe_answer_callback(call)
        bot.send_message(call.message.chat.id, "📤 <code>.py</code> <code>.js</code> <code>.html</code> <code>.zip</code>",
                         parse_mode='HTML')
    elif data == 'menu_upgrade':
        safe_answer_callback(call)
        handle_upgrade(call.message)
    elif data == 'redeem_key':
        safe_answer_callback(call)
        msg = bot.send_message(call.message.chat.id, "🔑 ZWEMO-XXXXX")
        bot.register_next_step_handler(msg, process_redeem_key)
    elif data.startswith('file_'):
        handle_file_click(call)
    elif data.startswith('approve_'):
        handle_approve_file(call)
    elif data.startswith('reject_'):
        handle_reject_file(call)
    elif data.startswith('start_'):
        handle_start_file(call)
    elif data.startswith('restart_'):
        handle_start_file(call, restart=True)
    elif data.startswith('stop_'):
        handle_stop_file(call)
    elif data.startswith('confirmdel_'):
        handle_confirm_delete(call)
    elif data.startswith('delete_'):
        handle_delete_file_callback(call)
    elif data.startswith('logs_'):
        handle_logs_callback(call)
    elif data.startswith('download_'):
        handle_download_callback(call)
    elif data.startswith('confirm_broadcast_'):
        handle_confirm_broadcast(call)
    elif data == 'cancel_broadcast':
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except Exception:
            pass
        safe_answer_callback(call, "❌")
    elif data in ('lock_bot', 'unlock_bot', 'enable_force_join', 'disable_force_join'):
        if user_id != OWNER_ID:
            safe_answer_callback(call, "❌", show_alert=True)
            return
        if data == 'lock_bot':
            bot_locked = True
        elif data == 'unlock_bot':
            bot_locked = False
        else:
            update_force_join_status(data == 'enable_force_join')
        safe_answer_callback(call, "✅")
        edit_or_send(call, settings_text(), settings_markup(user_id))
    elif data == 'admin_back':
        safe_answer_callback(call)
        handle_admin_panel(call.message, user_id)
    else:
        safe_answer_callback(call)


# ========== CLEANUP / MAIN ==========
def cleanup():
    with bot_scripts_lock:
        scripts = dict(bot_scripts)
    for info in scripts.values():
        kill_process_tree(info)
    if conn:
        try:
            conn.close()
        except Exception:
            pass


atexit.register(cleanup)

if __name__ == '__main__':
    logger.info("🚀 Starting...")
    keep_alive()
    if not install_nodejs():
        logger.warning("Node.js/npm not available")
    restore_html_sites()
    Thread(target=subscription_watcher, daemon=True).start()
    Thread(target=script_watchdog, daemon=True).start()
    Thread(target=restore_scripts, daemon=True).start()
    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=30, skip_pending=True)
        except Exception as e:
            logger.error(f"Polling error: {e}")
            time.sleep(5)
