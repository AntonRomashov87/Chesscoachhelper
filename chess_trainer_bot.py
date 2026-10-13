"""
♟️ Chess Trainer Bot v5.8 — RENDER, самовідновлення + імпорт учнів + книжкові ДЗ
Нове у v5.8:
  • «📚 Домашні завдання → 📖 Книжкові ДЗ»: сторінки з книг автоматично надсилаються в окремі групи
    за рівнями (4/3/2/1 розряд) за розкладом; книги завантажуються ZIP-архівом зі сторінками
  • у групах бот мовчить, відповідає лише на /hw_bind <рівень> від тренера
Було у v5.7:
  • «📥 Імпорт з файлу» (Список учнів): Excel .xlsx / CSV → учні додаються пачкою
  • телефони приводяться до формату +380XXXXXXXXX (вхід учня працює з будь-яким записом номера)
Що нового у v5.6 відносно v5.5:
  • стани користувачів зберігаються в MongoDB (перезапуск більше не "вбиває" меню)
  • автоперепідключення до MongoDB (watchdog кожні 60 с)
  • самопінг Render (RENDER_EXTERNAL_URL), щоб сервіс не засинав
  • робочі кнопки "🗑 Видалити ..." для всіх розділів
  • робоча відмітка відвідуваності (по групах)
  • робоче "🔗 Прив'язати батька до учня"
  • довгі списки діляться на кілька повідомлень (ліміт Telegram 4096)
Змінні середовища: BOT_TOKEN, TRAINER_ID, MONGODB_URI, HW_UPLOAD_KEY (ключ для завантаження книг із сайту; PORT і RENDER_EXTERNAL_URL Render задає сам)
"""

import csv
import io
import logging
import os
import re
import threading
import time
import urllib.request
from copy import deepcopy
from datetime import datetime
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
import hmac
import json

import telebot
from pymongo import MongoClient
from telebot import types

# ─────────────────────────────────────────────
# НАЛАШТУВАННЯ
# ─────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN")
TRAINER_ID = int(os.environ.get("TRAINER_ID", "0"))
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("SELF_URL")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("chess_bot")

# ─────────────────────────────────────────────
# MONGODB + АВТОПЕРЕПІДКЛЮЧЕННЯ
# ─────────────────────────────────────────────
mongo_client = None
mdb = None
db_connected = False
_last_connect_try = 0.0
_db_lock = threading.Lock()


def init_mongo() -> bool:
    """Одна спроба підключення. Повертає True, якщо вдалося."""
    global mongo_client, mdb, db_connected, _last_connect_try
    with _db_lock:
        _last_connect_try = time.time()
        uri = os.environ.get("MONGODB_URI")
        if not uri:
            logger.error("❌ MONGODB_URI не задано у змінних середовища Render")
            db_connected = False
            return False
        try:
            if mongo_client is not None:
                try:
                    mongo_client.close()
                except Exception:
                    pass
            mongo_client = MongoClient(
                uri,
                serverSelectionTimeoutMS=8000,
                connectTimeoutMS=8000,
                tls=True,
                tlsAllowInvalidCertificates=True,
            )
            mdb = mongo_client["chess_trainer"]
            mongo_client.admin.command("ping")
            db_connected = True
            logger.info("✅ MongoDB підключено")
            return True
        except Exception as e:
            logger.error(f"❌ MongoDB: {e}")
            db_connected = False
            return False


def ensure_db() -> bool:
    """Є конект — True. Нема — пробує перепідключитись (не частіше ніж раз на 15 с)."""
    if db_connected:
        return True
    if time.time() - _last_connect_try < 15:
        return False
    return init_mongo()


def _mark_db_failed(e: Exception, where: str):
    global db_connected
    logger.error(f"❌ Помилка БД ({where}): {e}")
    db_connected = False


def db_list(name: str) -> list:
    if not ensure_db():
        return []
    try:
        return list(mdb[name].find({}, {"_id": 0}))
    except Exception as e:
        _mark_db_failed(e, f"list {name}")
        return []


def db_insert(name: str, doc: dict) -> bool:
    if not ensure_db():
        return False
    try:
        mdb[name].insert_one(deepcopy(doc))
        return True
    except Exception as e:
        _mark_db_failed(e, f"insert {name}")
        return False


def db_delete_doc(name: str, doc: dict) -> bool:
    if not ensure_db():
        return False
    try:
        return mdb[name].delete_one(doc).deleted_count > 0
    except Exception as e:
        _mark_db_failed(e, f"delete {name}")
        return False


def db_get_students() -> list:
    return db_list("students")


def db_find_student_by_phone(phone: str):
    if not ensure_db():
        return None
    try:
        variants = list({phone.strip(), normalize_phone(phone)} - {""})
        return mdb["students"].find_one({"student_phone": {"$in": variants}}, {"_id": 0})
    except Exception as e:
        _mark_db_failed(e, "find student")
        return None


def db_insert_many(name: str, docs: list) -> bool:
    if not docs:
        return True
    if not ensure_db():
        return False
    try:
        mdb[name].insert_many([deepcopy(d) for d in docs])
        return True
    except Exception as e:
        _mark_db_failed(e, f"insert_many {name}")
        return False


def normalize_phone(raw) -> str:
    """Приводить номер до +380XXXXXXXXX. Якщо розпізнати не вдалося — повертає як є."""
    if raw is None:
        return ""
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    s = str(raw).strip()
    if not s:
        return ""
    s = re.split(r"[;,/\n]", s)[0]
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if len(digits) == 12 and digits.startswith("380"):
        return "+" + digits
    if len(digits) == 10 and digits.startswith("0"):
        return "+38" + digits
    if len(digits) == 9:
        return "+380" + digits
    return "+" + digits if s.startswith("+") else s


def _table_rows_from_file(filename: str, data: bytes) -> list:
    fn = (filename or "").lower()
    if fn.endswith((".xlsx", ".xlsm")):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise ValueError("На сервері немає openpyxl. Збережіть таблицю як CSV "
                             "(Файл → Зберегти як → CSV) і надішліть її.")
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
        wb.close()
        return rows
    if fn.endswith((".csv", ".tsv", ".txt")):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1251", errors="replace")
        first = text.splitlines()[0] if text.strip() else ""
        delim = max(";,\t|", key=lambda d: first.count(d))
        if first.count(delim) == 0:
            delim = ";"
        return [row for row in csv.reader(io.StringIO(text), delimiter=delim)]
    raise ValueError("Підтримуються лише файли .xlsx та .csv")


def _map_header(h):
    s = str(h or "").lower()
    if any(k in s for k in ("telegram", "телеграм", "tg", "chat id", "chat_id")) or s.strip() in ("id", "ід"):
        return "tg_id"
    if any(k in s for k in ("бать", "parent", "мама", "тато", "опікун")):
        return "parent_phone"
    if any(k in s for k in ("тел", "phone", "номер", "моб")):
        return "student_phone"
    if any(k in s for k in ("розряд", "rank", "звання")):
        return "rank"
    if any(k in s for k in ("груп", "group")):
        return "group"
    if any(k in s for k in ("піб", "пiб", "ім", "учн", "name", "прізв", "фіо", "фио", "дитин")):
        return "name"
    return None


def parse_students_table(filename: str, data: bytes):
    """Повертає (учні, кількість_порожніх_рядків, чи_розпізнано_заголовки)."""
    rows = _table_rows_from_file(filename, data)
    rows = [r for r in rows if any(c is not None and str(c).strip() for c in r)]
    if not rows:
        raise ValueError("Файл порожній")
    mapping = {}
    for i, h in enumerate(rows[0]):
        key = _map_header(h)
        if key and key not in mapping.values():
            mapping[i] = key
    has_header = "name" in mapping.values()
    if has_header:
        body = rows[1:]
    else:
        mapping = {0: "name", 1: "rank", 2: "group", 3: "parent_phone", 4: "student_phone"}
        body = rows
    if len(body) > 1000:
        raise ValueError("У файлі понад 1000 рядків — розбийте його на кілька.")
    students, empty = [], 0
    today = datetime.now().strftime("%d.%m.%Y")
    for r in body:
        rec = {"name": "", "rank": "", "group": "", "parent_phone": "", "student_phone": "", "tg_id": ""}
        for i, key in mapping.items():
            if i < len(r) and r[i] is not None:
                if key == "tg_id":
                    v = str(r[i]).strip()
                    if v.endswith(".0"):
                        v = v[:-2]
                    rec[key] = v if v.isdigit() else ""
                else:
                    rec[key] = normalize_phone(r[i]) if key.endswith("_phone") else str(r[i]).strip()
        rec["name"] = " ".join(rec["name"].split())
        if not rec["name"]:
            empty += 1
            continue
        rec["added"] = today
        students.append(rec)
    return students, empty, has_header


def db_get_parents() -> dict:
    result = {}
    for p in db_list("parents"):
        result[p["pid"]] = {
            "name": p.get("name", ""),
            "student": p.get("student", ""),
            "group": p.get("group", ""),
            "rank": p.get("rank", ""),
        }
    return result


def db_upsert_parent(pid: str, name: str):
    if not ensure_db():
        return
    try:
        mdb["parents"].update_one(
            {"pid": pid},
            {"$setOnInsert": {"pid": pid, "student": "", "group": "", "rank": ""},
             "$set": {"name": name}},
            upsert=True,
        )
    except Exception as e:
        _mark_db_failed(e, "upsert parent")


def db_link_parent_to_student(pid: str, student_name: str, group: str, rank: str) -> bool:
    if not ensure_db():
        return False
    try:
        mdb["parents"].update_one(
            {"pid": pid},
            {"$set": {"student": student_name, "group": group, "rank": rank}},
        )
        return True
    except Exception as e:
        _mark_db_failed(e, "link parent")
        return False


def db_get_student_users() -> dict:
    result = {}
    for s in db_list("student_users"):
        result[s["uid"]] = {
            "name": s.get("name", ""),
            "student_name": s.get("student_name", ""),
            "group": s.get("group", ""),
            "rank": s.get("rank", ""),
        }
    return result


def db_upsert_student_user(uid: str, name: str, student_name: str = "", group: str = "", rank: str = ""):
    if not ensure_db():
        return
    try:
        mdb["student_users"].update_one(
            {"uid": uid},
            {"$set": {"uid": uid, "name": name, "student_name": student_name,
                      "group": group, "rank": rank}},
            upsert=True,
        )
    except Exception as e:
        _mark_db_failed(e, "upsert student user")


def db_get_attendance() -> dict:
    result = {}
    for a in db_list("attendance"):
        result[a["key"]] = a
    return result


def db_save_attendance(key: str, record: dict) -> bool:
    if not ensure_db():
        return False
    try:
        data = deepcopy(record)
        data["key"] = key
        mdb["attendance"].update_one({"key": key}, {"$set": data}, upsert=True)
        return True
    except Exception as e:
        _mark_db_failed(e, "save attendance")
        return False


# ─────────────────────────────────────────────
# СТАНИ КОРИСТУВАЧІВ (кеш у пам'яті + збереження в MongoDB)
# ─────────────────────────────────────────────
_states: dict = {}  # uid -> (state, tmp)


def get_state(uid: int):
    if uid in _states:
        return _states[uid][0]
    if ensure_db():
        try:
            doc = mdb["bot_states"].find_one({"uid": uid}, {"_id": 0})
            if doc:
                _states[uid] = (doc.get("state"), doc.get("tmp") or {})
                return _states[uid][0]
        except Exception as e:
            _mark_db_failed(e, "get_state")
    return None


def get_tmp(uid: int) -> dict:
    get_state(uid)
    return (_states.get(uid) or (None, {}))[1] or {}


def set_state(uid: int, state, tmp: dict = None):
    tmp = tmp or {}
    _states[uid] = (state, tmp)
    if ensure_db():
        try:
            mdb["bot_states"].update_one(
                {"uid": uid},
                {"$set": {"uid": uid, "state": state, "tmp": tmp}},
                upsert=True,
            )
        except Exception as e:
            _mark_db_failed(e, "set_state")


# ─────────────────────────────────────────────
# HEALTH SERVER + САМОПІНГ + WATCHDOG
# ─────────────────────────────────────────────
HW_API_MAX = 9 * 1024 * 1024


class HealthHandler(BaseHTTPRequestHandler):
    # ── API для сторінки «Підготовка книги»: завантаження книг прямо в бота ──
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-HW-Key, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _hw_api(self, method):
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        length = int(self.headers.get("Content-Length") or 0)
        if length > HW_API_MAX:
            self._json(413, {"error": "Файл завеликий (макс. 9 МБ на сторінку)"})
            return
        body = self.rfile.read(length) if length else b""
        secret = os.environ.get("HW_UPLOAD_KEY", "")
        if not secret:
            self._json(503, {"error": "На сервері не задано змінну HW_UPLOAD_KEY"})
            return
        if not hmac.compare_digest(self.headers.get("X-HW-Key", ""), secret):
            self._json(401, {"error": "Невірний ключ"})
            return
        if not ensure_db():
            self._json(503, {"error": "База даних тимчасово недоступна"})
            return
        path = u.path
        try:
            if method == "GET" and path == "/hw/status":
                self._json(200, {"ok": True, "levels": [
                    {"key": d["key"], "title": d["title"], "total": d.get("total", 0), "next": d.get("next", 1),
                     "active": bool(d.get("active"))} for d in hw_levels()]})
                return
            key = q.get("level", "")
            if key not in dict(HW_DEFAULT_LEVELS):
                self._json(400, {"error": "Невідомий рівень"})
                return
            hw_levels()
            if method == "POST" and path == "/hw/clear":
                mdb["hw_pages"].delete_many({"level": key})
                hw_update(key, total=0, next=1, active=False, last_sent="")
                self._json(200, {"ok": True})
            elif method == "POST" and path == "/hw/page":
                page = int(q.get("page", "0"))
                if not 1 <= page <= 3000:
                    self._json(400, {"error": "Номер сторінки 1–3000"})
                    return
                if not (body[:3] == b"\xff\xd8\xff" or body[:8] == b"\x89PNG\r\n\x1a\n" or body[8:12] == b"WEBP"):
                    self._json(400, {"error": "Це не картинка"})
                    return
                hw_store_pages(key, [(page, body)])
                self._json(200, {"ok": True, "page": page})
            elif method == "POST" and path == "/hw/done":
                total = hw_total_pages(key)
                hw_update(key, total=total)
                d = hw_level(key)
                hw_alert(f"📥 {d['title']}: книгу завантажено через сайт. Сторінок у книзі: {total}.\n"
                         f"Далі: перевірте «🧪 Надіслати мені» і ввімкніть розсилку.")
                self._json(200, {"ok": True, "total": total})
            else:
                self._json(404, {"error": "Невідомий маршрут"})
        except Exception as e:
            logger.error(f"hw api {path}: {e}")
            self._json(500, {"error": str(e)[:200]})

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path.startswith("/hw/"):
            self._hw_api("POST")
        else:
            self._json(404, {"error": "not found"})

    def do_GET(self):
        if self.path.startswith("/hw/"):
            self._hw_api("GET")
            return
        try:
            self.send_response(200)
            self.send_header("Content-type", "text/html; charset=utf-8")
            self.end_headers()
            html = (
                "<html><body><h1>♟️ Chess Trainer Bot v5.8</h1>"
                "<p>Status: <b style='color:green'>ALIVE</b></p>"
                f"<p>DB: {'✅ Connected' if db_connected else '❌ Disconnected'}</p>"
                f"<p>Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>"
                "</body></html>"
            )
            self.wfile.write(html.encode("utf-8"))
        except Exception as e:
            logger.error(f"Health check error: {e}")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info(f"✅ Health server на порту {port}")


def self_ping_loop():
    """Раз на 10 хв стукаємо у власний публічний URL, щоб Render не присипляв сервіс."""
    if not SELF_URL:
        logger.warning("⚠️ RENDER_EXTERNAL_URL не задано — самопінг вимкнено. "
                       "Налаштуйте UptimeRobot на URL сервісу.")
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(SELF_URL, timeout=20).read(64)
            logger.info("🏓 self-ping OK")
        except Exception as e:
            logger.warning(f"self-ping не вдався: {e}")


def db_watchdog_loop():
    """Раз на 60 с перевіряє зв'язок із MongoDB і перепідключається при потребі."""
    global db_connected
    while True:
        time.sleep(60)
        try:
            if db_connected:
                mongo_client.admin.command("ping")
            else:
                init_mongo()
        except Exception as e:
            logger.warning(f"watchdog: втрачено зв'язок із MongoDB ({e})")
            db_connected = False
            init_mongo()


# ─────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────
def group_matches(user_group: str, user_rank: str, target_group: str) -> bool:
    if not target_group or target_group.lower() in ("всі", "all", ""):
        return True
    t = target_group.lower()
    return (user_group.lower() == t or user_rank.lower() == t
            or t in user_group.lower() or t in user_rank.lower())


def is_trainer(user_id: int) -> bool:
    return user_id == TRAINER_ID


def send(chat_id, text, kb=None, **kw):
    """Надсилає текст, ділячи довгі повідомлення; клавіатура — на останньому шматку."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3500:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    if not chunks:
        chunks = [text or "—"]
    for i, ch in enumerate(chunks):
        last = i == len(chunks) - 1
        bot.send_message(chat_id, ch.rstrip(), reply_markup=kb if last else None, **kw)


def notify_group(target_group: str, text: str) -> int:
    if not ensure_db():
        logger.warning("⚠️ Розсилка неможлива: немає БД")
        return 0
    sent = 0
    for pid, info in db_get_parents().items():
        if group_matches(info.get("group", ""), info.get("rank", ""), target_group):
            try:
                bot.send_message(int(pid), text)
                sent += 1
                time.sleep(0.05)
            except Exception as e:
                logger.error(f"Батькові {pid}: {e}")
    for uid, info in db_get_student_users().items():
        if group_matches(info.get("group", ""), info.get("rank", ""), target_group):
            try:
                bot.send_message(int(uid), text)
                sent += 1
                time.sleep(0.05)
            except Exception as e:
                logger.error(f"Учню {uid}: {e}")
    return sent


def notify_all(text: str) -> int:
    return notify_group("", text)


def kb_of(*rows):
    k = types.ReplyKeyboardMarkup(resize_keyboard=True)
    for r in rows:
        k.add(*r)
    return k


# ─────────────────────────────────────────────
# КЛАВІАТУРИ
# ─────────────────────────────────────────────
def main_keyboard():
    return kb_of(("📋 Список учнів", "📅 Розклад занять"),
                 ("📚 Домашні завдання", "📢 Новини/Оголошення"),
                 ("🎓 Матеріали", "💬 Чат з батьками"),
                 ("✅ Відвідуваність", "🏆 Турніри"))


def back_keyboard():
    return kb_of(("⬅️ Головне меню",))


def students_keyboard():
    return kb_of(("➕ Додати учня", "🗑 Видалити учня"), ("📄 Показати всіх", "⬅️ Головне меню"), ("📥 Імпорт з файлу",))


def schedule_keyboard():
    return kb_of(("➕ Додати заняття", "📋 Показати розклад"), ("🗑 Видалити заняття", "⬅️ Головне меню"))


def homework_keyboard():
    return kb_of(("➕ Задати домашнє", "📋 Показати завдання"), ("🗑 Видалити завдання", "📖 Книжкові ДЗ"),
                 ("⬅️ Головне меню",))


def news_keyboard():
    return kb_of(("➕ Додати новину", "📋 Показати новини"), ("🗑 Видалити новину", "⬅️ Головне меню"))


def materials_keyboard():
    return kb_of(("➕ Додати матеріал", "📋 Показати матеріали"), ("🗑 Видалити матеріал", "⬅️ Головне меню"))


def chat_keyboard():
    return kb_of(("📣 Розіслати всім батькам", "👥 Список батьків"),
                 ("🔗 Прив'язати батька до учня", "⬅️ Головне меню"))


def attendance_keyboard():
    return kb_of(("📝 Відмітити відвідуваність", "📊 Статистика відвідуваності"),
                 ("📋 Журнал за датою", "⬅️ Головне меню"))


def tournaments_keyboard():
    return kb_of(("➕ Додати турнір", "📋 Показати турніри"), ("🗑 Видалити турнір", "⬅️ Головне меню"))


def parent_keyboard():
    return kb_of(("📅 Розклад занять", "📚 Домашні завдання"), ("✅ Відвідуваність дитини", "🏆 Турніри"))


def student_keyboard():
    return kb_of(("📅 Розклад занять", "📚 Домашні завдання"),
                 ("✅ Моя відвідуваність", "🎓 Навчальні матеріали"), ("🏆 Турніри",))


def role_keyboard():
    return kb_of(("♟️ Я учень",), ("👨‍👩‍👦 Я батько/мати",))


# ─────────────────────────────────────────────
# BOT + РОУТЕР СТАНІВ
# ─────────────────────────────────────────────
bot = telebot.TeleBot(BOT_TOKEN or "0:placeholder", threaded=False)

STATE_HANDLERS = {}


def state_handler(name):
    def deco(fn):
        STATE_HANDLERS[name] = fn
        return fn
    return deco


def go_main(uid):
    set_state(uid, "main_menu")
    send(uid, "Головне меню:", main_keyboard())


def db_down(uid, kb=None):
    send(uid, "⚠️ База даних тимчасово недоступна, пробую відновити зв'язок. Спробуйте за хвилину.", kb)


# ─────────────────────────────────────────────
# /start, /menu
# ─────────────────────────────────────────────
@bot.message_handler(commands=["start", "menu"])
def start(message):
    if message.chat.type != "private":
        return  # у групах бот мовчить, крім /hw_bind
    uid = message.from_user.id
    user = message.from_user

    if is_trainer(uid):
        set_state(uid, "main_menu")
        send(uid, f"♟️ Вітаємо, тренере {user.first_name}!\n\nОберіть розділ 👇", main_keyboard())
        return

    if not ensure_db():
        send(uid, f"👋 Вітаємо, {user.first_name}!\n\n⚠️ База даних тимчасово недоступна. Спробуйте за хвилину.",
             types.ReplyKeyboardRemove())
        return

    s_users = db_get_student_users()
    if str(uid) in s_users:
        info = s_users[str(uid)]
        set_state(uid, "student_menu")
        send(uid, f"♟️ Вітаємо, {info['student_name']}!\n"
                  f"👥 Група: {info.get('group', '')} | 🏅 Розряд: {info.get('rank', '')}",
             student_keyboard())
        return

    parents = db_get_parents()
    if str(uid) in parents:
        info = parents[str(uid)]
        set_state(uid, "parent_menu")
        send(uid, f"👋 Вітаємо, {user.first_name}!\n👤 Дитина: {info.get('student') or 'ще не прив’язано'}",
             parent_keyboard())
        return

    set_state(uid, "choose_role")
    send(uid, f"👋 Вітаємо, {user.first_name}!\n\nБудь ласка, оберіть хто ви:", role_keyboard())


# ─────────────────────────────────────────────
# ВИБІР РОЛІ / РЕЄСТРАЦІЯ
# ─────────────────────────────────────────────
@state_handler("choose_role")
def choose_role(message):
    uid = message.from_user.id
    text = message.text

    if text == "♟️ Я учень":
        set_state(uid, "register_student")
        send(uid, "📱 Введіть номер телефону, який вказав тренер при реєстрації:\n\nФормат: +380991234567",
             kb_of(("⬅️ Назад",)))
    elif text == "👨‍👩‍👦 Я батько/мати":
        if not ensure_db():
            db_down(uid, role_keyboard())
            return
        db_upsert_parent(str(uid), message.from_user.full_name)
        set_state(uid, "parent_menu")
        send(uid, "✅ Ви зареєстровані як батько/мати!\n\nТренер прив'яже вас до вашої дитини.\n"
                  "До того часу ви можете переглядати розклад та домашні завдання.",
             parent_keyboard())
    else:
        send(uid, "Оберіть, будь ласка, кнопкою:", role_keyboard())


@state_handler("register_student")
def register_student(message):
    uid = message.from_user.id
    text = (message.text or "").strip()

    if text == "⬅️ Назад":
        set_state(uid, "choose_role")
        send(uid, "Оберіть роль:", role_keyboard())
        return
    if not ensure_db():
        db_down(uid)
        return

    student = db_find_student_by_phone(text)
    if not student:
        send(uid, "❌ Номер телефону не знайдено в базі.\n\nПеревірте номер або зверніться до тренера.\n\n"
                  "Спробуйте ще раз:", kb_of(("⬅️ Назад",)))
        return

    db_upsert_student_user(str(uid), message.from_user.full_name, student["name"],
                           student.get("group", ""), student.get("rank", ""))
    set_state(uid, "student_menu")
    send(uid, f"✅ Вітаємо, {student['name']}!\n\n👥 Ваша група: {student.get('group', '—')}\n"
              f"🏅 Розряд: {student.get('rank', '—')}\n\n"
              "Тепер ви маєте доступ до розкладу, домашніх завдань та матеріалів ♟️",
         student_keyboard())


# ─────────────────────────────────────────────
# СПІЛЬНІ ПЕРЕГЛЯДИ ДЛЯ УЧНЯ / БАТЬКА
# ─────────────────────────────────────────────
DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]


def view_schedule(uid, grp, rank, kb, title_suffix=""):
    items = [s for s in db_list("schedule") if group_matches(grp, rank, s.get("group", ""))]
    if not items:
        send(uid, "📭 Занять для вашої групи не знайдено.", kb)
        return
    items.sort(key=lambda x: DAYS.index(x["day"]) if x.get("day") in DAYS else 9)
    msg = f"📅 Розклад занять{title_suffix}:\n\n" + "".join(
        f"📌 {s['day']} {s['time']} — {s['group']} ({s['place']})\n" for s in items)
    send(uid, msg, kb)


def view_homework(uid, grp, rank, kb, title_suffix=""):
    items = [h for h in db_list("homework") if group_matches(grp, rank, h.get("group", ""))]
    if not items:
        send(uid, "📭 Домашніх завдань для вашої групи немає.", kb)
        return
    msg = f"📚 Домашні завдання{title_suffix}:\n\n"
    for i, h in enumerate(items, 1):
        msg += f"{i}. [{h['group']}] {h['task']}\n   📅 До: {h['deadline']}\n\n"
    send(uid, msg, kb)


def view_tournaments(uid, grp, rank, kb):
    items = [t for t in db_list("tournaments") if group_matches(grp, rank, t.get("for_group", ""))]
    if not items:
        send(uid, "📭 Турнірів для вашої групи немає.", kb)
        return
    msg = "🏆 Турніри:\n\n"
    for i, t in enumerate(items, 1):
        msg += (f"{i}. {t['title']}\n   📅 {t['date']}\n   📍 {t['place']}\n"
                f"   👥 Для: {t.get('for_group', 'Всі')}\n   ℹ️ {t['info']}\n\n")
    send(uid, msg, kb)


def attendance_counts(student_name):
    present = absent = 0
    for rec in db_get_attendance().values():
        if student_name in rec.get("present", []):
            present += 1
        elif student_name in rec.get("absent", []):
            absent += 1
    total = present + absent
    return present, absent, (round(present / total * 100) if total else 0)


# ─────────────────────────────────────────────
# МЕНЮ УЧНЯ
# ─────────────────────────────────────────────
@state_handler("student_menu")
def student_menu_handler(message):
    uid = message.from_user.id
    text = message.text
    kb = student_keyboard()

    if not ensure_db():
        db_down(uid, kb)
        return

    info = db_get_student_users().get(str(uid))
    if not info:
        start(message)
        return
    name, grp, rank = info.get("student_name", ""), info.get("group", ""), info.get("rank", "")

    if text == "📅 Розклад занять":
        view_schedule(uid, grp, rank, kb, f" для групи {grp}")
    elif text == "📚 Домашні завдання":
        view_homework(uid, grp, rank, kb, f" для групи {grp}")
    elif text == "✅ Моя відвідуваність":
        p, a, pct = attendance_counts(name)
        send(uid, f"✅ Моя відвідуваність\n\n👤 {name}\n👥 Група: {grp} | 🏅 {rank}\n"
                  f"✔️ Був(ла): {p} занять\n❌ Пропустив(ла): {a} занять\n📊 Відсоток: {pct}%", kb)
    elif text == "🎓 Навчальні матеріали":
        mats = db_list("materials")
        if not mats:
            send(uid, "📭 Матеріалів ще немає.", kb)
        else:
            msg = "🎓 Навчальні матеріали:\n\n"
            for i, m in enumerate(mats, 1):
                msg += f"{i}. {m['title']}\n   🔗 {m['link']}\n   📁 {m['category']}\n\n"
            send(uid, msg, kb)
    elif text == "🏆 Турніри":
        view_tournaments(uid, grp, rank, kb)
    else:
        send(uid, "Оберіть пункт меню 👇", kb)


# ─────────────────────────────────────────────
# МЕНЮ БАТЬКІВ
# ─────────────────────────────────────────────
@state_handler("parent_menu")
def parent_menu_handler(message):
    uid = message.from_user.id
    text = message.text
    kb = parent_keyboard()

    if not ensure_db():
        db_down(uid, kb)
        return

    info = db_get_parents().get(str(uid))
    if info is None:
        start(message)
        return
    grp, rank, child = info.get("group", ""), info.get("rank", ""), info.get("student", "")
    suffix = f" ({child})" if child else ""

    if text == "📅 Розклад занять":
        view_schedule(uid, grp, rank, kb, suffix)
    elif text == "📚 Домашні завдання":
        view_homework(uid, grp, rank, kb, suffix)
    elif text == "✅ Відвідуваність дитини":
        if not child:
            send(uid, "⚠️ Вашу дитину ще не прив'язано.\nЗверніться до тренера.", kb)
            return
        p, a, pct = attendance_counts(child)
        send(uid, f"✅ Відвідуваність: {child}\n\n👥 Група: {grp} | 🏅 {rank}\n"
                  f"✔️ Був(ла): {p} занять\n❌ Пропустив(ла): {a} занять\n📊 Відсоток: {pct}%", kb)
    elif text == "🏆 Турніри":
        view_tournaments(uid, grp, rank, kb)
    else:
        send(uid, "Оберіть пункт меню 👇", kb)


# ─────────────────────────────────────────────
# ГОЛОВНЕ МЕНЮ ТРЕНЕРА
# ─────────────────────────────────────────────
def trainer_only(fn):
    def wrapper(message):
        if not is_trainer(message.from_user.id):
            start(message)
            return
        fn(message)
    wrapper.__name__ = fn.__name__
    return wrapper


@state_handler("main_menu")
@trainer_only
def main_menu_handler(message):
    uid = message.from_user.id
    text = message.text
    sections = {
        "📋 Список учнів": ("students_menu", "👦 Управління учнями:", students_keyboard),
        "📅 Розклад занять": ("schedule_menu", "📅 Управління розкладом:", schedule_keyboard),
        "📚 Домашні завдання": ("homework_menu", "📚 Домашні завдання:", homework_keyboard),
        "📢 Новини/Оголошення": ("news_menu", "📢 Новини школи:", news_keyboard),
        "🎓 Матеріали": ("materials_menu", "🎓 Навчальні матеріали:", materials_keyboard),
        "✅ Відвідуваність": ("attendance_menu", "✅ Журнал відвідуваності:", attendance_keyboard),
        "🏆 Турніри": ("tournaments_menu", "🏆 Управління турнірами:", tournaments_keyboard),
    }
    if text in sections:
        st, title, kbf = sections[text]
        set_state(uid, st)
        send(uid, title, kbf())
    elif text == "💬 Чат з батьками":
        n = len(db_get_parents())
        set_state(uid, "chat_menu")
        send(uid, f"💬 Комунікація з батьками\n👥 Зареєстровано батьків: {n}", chat_keyboard())
    else:
        send(uid, "Оберіть розділ 👇", main_keyboard())


# ─────────────────────────────────────────────
# ВИДАЛЕННЯ (спільна логіка для всіх розділів)
# ─────────────────────────────────────────────
DELETE_KINDS = {
    "students": dict(coll="students", label="учня", menu="students_menu", kb=students_keyboard,
                     fmt=lambda s: f"{s.get('name', '?')} ({s.get('group', '—')})"),
    "schedule": dict(coll="schedule", label="заняття", menu="schedule_menu", kb=schedule_keyboard,
                     fmt=lambda s: f"{s.get('day', '')} {s.get('time', '')} — {s.get('group', '')} ({s.get('place', '')})"),
    "homework": dict(coll="homework", label="завдання", menu="homework_menu", kb=homework_keyboard,
                     fmt=lambda h: f"[{h.get('group', '')}] {h.get('task', '')} (до {h.get('deadline', '')})"),
    "news": dict(coll="news", label="новину", menu="news_menu", kb=news_keyboard,
                 fmt=lambda n: f"{n.get('title', '')} ({n.get('date', '')})"),
    "materials": dict(coll="materials", label="матеріал", menu="materials_menu", kb=materials_keyboard,
                      fmt=lambda m: f"{m.get('title', '')}"),
    "tournaments": dict(coll="tournaments", label="турнір", menu="tournaments_menu", kb=tournaments_keyboard,
                        fmt=lambda t: f"{t.get('title', '')} ({t.get('date', '')})"),
}


def start_delete(uid, kind):
    cfg = DELETE_KINDS[kind]
    items = db_list(cfg["coll"])
    if not items:
        send(uid, "📭 Видаляти нічого — список порожній.", cfg["kb"]())
        return
    msg = f"🗑 Яке саме {cfg['label']} видалити? Введіть номер:\n\n"
    for i, it in enumerate(items, 1):
        msg += f"{i}. {cfg['fmt'](it)}\n"
    set_state(uid, "delete_pick", {"kind": kind})
    send(uid, msg, kb_of(("⬅️ Скасувати",)))


@state_handler("delete_pick")
@trainer_only
def delete_pick(message):
    uid = message.from_user.id
    kind = get_tmp(uid).get("kind")
    cfg = DELETE_KINDS.get(kind)
    if not cfg:
        go_main(uid)
        return
    text = (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, cfg["menu"])
        send(uid, "Скасовано.", cfg["kb"]())
        return
    items = db_list(cfg["coll"])
    if not text.isdigit() or not (1 <= int(text) <= len(items)):
        send(uid, f"Введіть номер від 1 до {len(items)} або натисніть «Скасувати».")
        return
    item = items[int(text) - 1]
    ok = db_delete_doc(cfg["coll"], item)
    set_state(uid, cfg["menu"])
    if ok:
        send(uid, f"✅ Видалено: {cfg['fmt'](item)}", cfg["kb"]())
    else:
        send(uid, "❌ Не вдалося видалити (проблема з базою). Спробуйте ще раз.", cfg["kb"]())


# ─────────────────────────────────────────────
# УЧНІ
# ─────────────────────────────────────────────
@state_handler("students_menu")
@trainer_only
def students_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, students_keyboard())
        return
    if text == "📄 Показати всіх":
        students = db_get_students()
        if not students:
            send(uid, "📭 Список учнів порожній.", students_keyboard())
            return
        msg = "📋 Список учнів:\n\n"
        for i, s in enumerate(students, 1):
            msg += (f"{i}. {s['name']}\n   🏅 {s.get('rank', '—')} | 👥 {s.get('group', '—')}\n"
                    f"   👨‍👩‍👦 {s.get('parent_phone', '—')} | 📱 {s.get('student_phone', '—')}\n\n")
        send(uid, msg, students_keyboard())
    elif text == "➕ Додати учня":
        set_state(uid, "add_student")
        send(uid, "Введіть дані учня у форматі:\n<b>Ім'я | Розряд | Група | Тел.батьків | Тел.учня</b>\n\n"
                  "Приклад:\nОлег Іванов | 1-2 розряд | 1-2 розряд | +380991234567 | +380671234567",
             back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити учня":
        start_delete(uid, "students")
    elif text == "📥 Імпорт з файлу":
        set_state(uid, "import_file")
        send(uid, "📥 Надішліть мені файл <b>.xlsx</b> або <b>.csv</b> зі списком учнів (у Google Таблицях: Файл → Завантажити → Excel або CSV).\n\nПерший рядок — заголовки, наприклад:\n<b>ПІБ | Розряд | Група | Тел. батьків | Тел. учня</b>\nПорядок стовпців довільний. Учні з однаковим ПІБ, які вже є в базі, пропускаються.",
             kb_of(("⬅️ Скасувати",)), parse_mode="HTML")
    else:
        send(uid, "Оберіть дію 👇", students_keyboard())


@state_handler("add_student")
@trainer_only
def add_student(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, students_keyboard())
        set_state(uid, "students_menu")
        return
    try:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 4:
            raise ValueError(f"Потрібно мінімум 4 поля через |, отримано {len(parts)}")
        student = {
            "name": parts[0], "rank": parts[1], "group": parts[2], "parent_phone": normalize_phone(parts[3]),
            "student_phone": normalize_phone(parts[4]) if len(parts) > 4 else "",
            "added": datetime.now().strftime("%d.%m.%Y"),
        }
        if not db_insert("students", student):
            raise RuntimeError("не вдалося записати в базу")
        msg = f"✅ Учня {student['name']} додано!\n\n🏅 Розряд: {student['rank']}\n👥 Група: {student['group']}\n"
        msg += (f"\n📱 Учень може увійти через номер: {student['student_phone']}"
                if student["student_phone"] else "\n⚠️ Телефон учня не вказано")
        set_state(uid, "students_menu")
        send(uid, msg, students_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат:\n<b>Ім'я | Розряд | Група | Тел.батьків | Тел.учня</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# ІМПОРТ УЧНІВ З ФАЙЛУ (.xlsx / .csv)
# ─────────────────────────────────────────────
@state_handler("import_file")
@trainer_only
def import_file_prompt(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, "students_menu")
        send(uid, "Скасовано.", students_keyboard())
        return
    send(uid, "Надішліть файл .xlsx або .csv (саме як документ) або натисніть «Скасувати».",
         kb_of(("⬅️ Скасувати",)))


@bot.message_handler(content_types=["document"])
def on_document(message):
    uid = message.from_user.id
    try:
        if message.chat.type != "private" or not is_trainer(uid):
            return
        st = get_state(uid)
        if st == "hw_upload":
            hw_receive_zip(message)
            return
        if st != "import_file":
            return
        doc = message.document
        if doc.file_size and doc.file_size > 5 * 1024 * 1024:
            send(uid, "❌ Файл завеликий (максимум 5 МБ).")
            return
        if not ensure_db():
            db_down(uid)
            return
        data = bot.download_file(bot.get_file(doc.file_id).file_path)
        try:
            parsed, empty, has_header = parse_students_table(doc.file_name, data)
        except ValueError as e:
            send(uid, f"❌ {e}")
            return

        existing = {" ".join(x.get("name", "").lower().split()) for x in db_get_students()}
        to_add, dups = [], []
        for st in parsed:
            key = " ".join(st["name"].lower().split())
            if key in existing:
                dups.append(st["name"])
                continue
            existing.add(key)
            to_add.append(st)
        if not db_insert_many("students", to_add):
            send(uid, "❌ Не вдалося записати в базу. Спробуйте ще раз за хвилину.")
            return

        linked = 0
        for st_ in to_add:
            if st_.get("tg_id"):
                db_upsert_student_user(st_["tg_id"], st_["name"], st_["name"], st_.get("group", ""), st_.get("rank", ""))
                linked += 1
        no_phone = [st["name"] for st in to_add if not st["student_phone"] and not st.get("tg_id")]
        msg = f"✅ Імпорт завершено!\n\n➕ Додано учнів: {len(to_add)}\n"
        if linked:
            msg += f"🔗 Одразу підключено за Telegram ID: {linked}\n"
        if dups:
            msg += f"⏭ Пропущено дублікатів: {len(dups)}\n"
        if empty:
            msg += f"⚠️ Рядків без ПІБ: {empty}\n"
        if no_phone:
            msg += (f"📵 Без телефону учня: {len(no_phone)} (вони не зможуть увійти за номером)\n")
        if not has_header:
            msg += "\nℹ️ Заголовки не розпізнано — прочитано за порядком: ПІБ | Розряд | Група | Тел. батьків | Тел. учня"
        set_state(uid, "students_menu")
        send(uid, msg, students_keyboard())
    except Exception as e:
        logger.exception(f"Помилка імпорту від {uid}: {e}")
        try:
            send(uid, f"❌ Не вдалося прочитати файл: {e}")
        except Exception:
            pass


# ─────────────────────────────────────────────
# РОЗКЛАД
# ─────────────────────────────────────────────
@state_handler("schedule_menu")
@trainer_only
def schedule_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, schedule_keyboard())
        return
    if text == "📋 Показати розклад":
        schedule = db_list("schedule")
        if not schedule:
            send(uid, "📭 Розклад порожній.", schedule_keyboard())
            return
        schedule.sort(key=lambda x: DAYS.index(x["day"]) if x.get("day") in DAYS else 9)
        send(uid, "📅 Розклад занять:\n\n" + "".join(
            f"📌 {s['day']} {s['time']} — {s['group']} ({s['place']})\n" for s in schedule),
             schedule_keyboard())
    elif text == "➕ Додати заняття":
        set_state(uid, "add_schedule")
        send(uid, "Введіть заняття у форматі:\n<b>День | Час | Група | Місце</b>\n\n"
                  "Приклад: Пн | 17:00 | 1-2 розряд | Зал №1", back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити заняття":
        start_delete(uid, "schedule")
    else:
        send(uid, "Оберіть дію 👇", schedule_keyboard())


@state_handler("add_schedule")
@trainer_only
def add_schedule(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    try:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 4:
            raise ValueError("Потрібно 4 поля")
        entry = {"day": parts[0], "time": parts[1], "group": parts[2], "place": parts[3]}
        if not db_insert("schedule", entry):
            raise RuntimeError("не вдалося записати в базу")
        sent = notify_group(entry["group"], f"📅 Нове заняття в розкладі!\n\n"
                                            f"📌 {entry['day']} о {entry['time']}\n📍 {entry['place']}")
        set_state(uid, "schedule_menu")
        send(uid, f"✅ Заняття {entry['day']} {entry['time']} для групи {entry['group']} додано!\n"
                  f"📨 Надіслано {sent} повідомлень.", schedule_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат: <b>День | Час | Група | Місце</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# ДОМАШНІ ЗАВДАННЯ
# ─────────────────────────────────────────────
@state_handler("homework_menu")
@trainer_only
def homework_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, homework_keyboard())
        return
    if text == "📋 Показати завдання":
        hw = db_list("homework")
        if not hw:
            send(uid, "📭 Завдань немає.", homework_keyboard())
            return
        msg = "📚 Домашні завдання:\n\n"
        for i, h in enumerate(hw, 1):
            msg += f"{i}. [{h['group']}] {h['task']}\n   📅 До: {h['deadline']}\n\n"
        send(uid, msg, homework_keyboard())
    elif text == "➕ Задати домашнє":
        set_state(uid, "add_homework")
        send(uid, "Введіть завдання у форматі:\n<b>Група | Завдання | Дедлайн</b>\n\n"
                  "Приклад: 1-2 розряд | Вивчити захист Філідора | 15.03.2026",
             back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити завдання":
        start_delete(uid, "homework")
    elif text == "📖 Книжкові ДЗ":
        set_state(uid, "hw_menu")
        send(uid, "📖 Автоматична розсилка сторінок із книг.\nОберіть рівень 👇", hw_menu_keyboard())
    else:
        send(uid, "Оберіть дію 👇", homework_keyboard())


@state_handler("add_homework")
@trainer_only
def add_homework(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    try:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            raise ValueError("Потрібно 3 поля")
        hw = {"group": parts[0], "task": parts[1], "deadline": parts[2],
              "created": datetime.now().strftime("%d.%m.%Y")}
        if not db_insert("homework", hw):
            raise RuntimeError("не вдалося записати в базу")
        sent = notify_group(hw["group"], f"📚 Нове домашнє завдання!\n\n👥 Група: {hw['group']}\n"
                                         f"📝 {hw['task']}\n📅 До: {hw['deadline']}")
        set_state(uid, "homework_menu")
        send(uid, f"✅ Завдання для групи {hw['group']} додано!\n📨 Надіслано {sent} повідомлень.",
             homework_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат: <b>Група | Завдання | Дедлайн</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# НОВИНИ
# ─────────────────────────────────────────────
@state_handler("news_menu")
@trainer_only
def news_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, news_keyboard())
        return
    if text == "📋 Показати новини":
        news = db_list("news")
        if not news:
            send(uid, "📭 Новин немає.", news_keyboard())
            return
        msg = "📢 Новини:\n\n"
        for i, n in enumerate(news, 1):
            msg += f"{i}. {n['title']}\n   {n['text']}\n   📅 {n['date']}\n\n"
        send(uid, msg, news_keyboard())
    elif text == "➕ Додати новину":
        set_state(uid, "add_news")
        send(uid, "Введіть новину у форматі:\n<b>Заголовок | Текст</b>\n\n"
                  "💡 Новини надсилаються ВСІМ батькам і учням", back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити новину":
        start_delete(uid, "news")
    else:
        send(uid, "Оберіть дію 👇", news_keyboard())


@state_handler("add_news")
@trainer_only
def add_news(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    try:
        parts = [p.strip() for p in text.split("|", 1)]
        if len(parts) < 2:
            raise ValueError("Потрібно 2 поля")
        item = {"title": parts[0], "text": parts[1], "date": datetime.now().strftime("%d.%m.%Y")}
        if not db_insert("news", item):
            raise RuntimeError("не вдалося записати в базу")
        sent = notify_all(f"📢 {item['title']}\n\n{item['text']}")
        set_state(uid, "news_menu")
        send(uid, f"✅ Новину опубліковано! Надіслано {sent} повідомлень.", news_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат: <b>Заголовок | Текст</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# МАТЕРІАЛИ
# ─────────────────────────────────────────────
@state_handler("materials_menu")
@trainer_only
def materials_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, materials_keyboard())
        return
    if text == "📋 Показати матеріали":
        mats = db_list("materials")
        if not mats:
            send(uid, "📭 Матеріалів немає.", materials_keyboard())
            return
        msg = "🎓 Навчальні матеріали:\n\n"
        for i, m in enumerate(mats, 1):
            msg += f"{i}. {m['title']}\n   🔗 {m['link']}\n   📁 {m['category']}\n\n"
        send(uid, msg, materials_keyboard())
    elif text == "➕ Додати матеріал":
        set_state(uid, "add_material")
        send(uid, "Введіть матеріал у форматі:\n<b>Назва | Посилання | Категорія</b>\n\n"
                  "Приклад: Збірник задач | https://example.com | Задачники",
             back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити матеріал":
        start_delete(uid, "materials")
    else:
        send(uid, "Оберіть дію 👇", materials_keyboard())


@state_handler("add_material")
@trainer_only
def add_material(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    try:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            raise ValueError("Потрібно 3 поля")
        mat = {"title": parts[0], "link": parts[1], "category": parts[2],
               "date": datetime.now().strftime("%d.%m.%Y")}
        if not db_insert("materials", mat):
            raise RuntimeError("не вдалося записати в базу")
        set_state(uid, "materials_menu")
        send(uid, f"✅ Матеріал «{mat['title']}» додано!", materials_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат: <b>Назва | Посилання | Категорія</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# ТУРНІРИ
# ─────────────────────────────────────────────
@state_handler("tournaments_menu")
@trainer_only
def tournaments_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, tournaments_keyboard())
        return
    if text == "📋 Показати турніри":
        ts = db_list("tournaments")
        if not ts:
            send(uid, "📭 Турнірів немає.", tournaments_keyboard())
            return
        msg = "🏆 Турніри:\n\n"
        for i, t in enumerate(ts, 1):
            msg += (f"{i}. {t['title']}\n   📅 {t['date']} | 📍 {t['place']}\n"
                    f"   👥 Для: {t.get('for_group', 'Всі')}\n   ℹ️ {t['info']}\n\n")
        send(uid, msg, tournaments_keyboard())
    elif text == "➕ Додати турнір":
        set_state(uid, "add_tournament")
        send(uid, "Введіть турнір у форматі:\n<b>Назва | Дата | Місце | Для кого | Інфо</b>\n\n"
                  "Приклад:\nКубок міста | 15.04.2026 | ДЮСШ №3 | 1-2 розряд | Реєстрація до 10.04",
             back_keyboard(), parse_mode="HTML")
    elif text == "🗑 Видалити турнір":
        start_delete(uid, "tournaments")
    else:
        send(uid, "Оберіть дію 👇", tournaments_keyboard())


@state_handler("add_tournament")
@trainer_only
def add_tournament(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    try:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 5:
            raise ValueError("Потрібно 5 полів")
        t = {"title": parts[0], "date": parts[1], "place": parts[2],
             "for_group": parts[3], "info": parts[4]}
        if not db_insert("tournaments", t):
            raise RuntimeError("не вдалося записати в базу")
        sent = notify_group(t["for_group"], f"🏆 Новий турнір!\n\n{t['title']}\n📅 {t['date']}\n"
                                            f"📍 {t['place']}\n👥 Для: {t['for_group']}\nℹ️ {t['info']}")
        set_state(uid, "tournaments_menu")
        send(uid, f"✅ Турнір додано!\n👥 Для: {t['for_group']}\n📨 Надіслано {sent} повідомлень.",
             tournaments_keyboard())
    except Exception as e:
        send(uid, f"❌ Помилка: {e}\n\nФормат: <b>Назва | Дата | Місце | Для кого | Інфо</b>",
             back_keyboard(), parse_mode="HTML")


# ─────────────────────────────────────────────
# ЧАТ З БАТЬКАМИ (розсилка, список, прив'язка)
# ─────────────────────────────────────────────
@state_handler("chat_menu")
@trainer_only
def chat_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, chat_keyboard())
        return
    if text == "👥 Список батьків":
        parents = db_get_parents()
        if not parents:
            send(uid, "📭 Жоден батько ще не зареєструвався.", chat_keyboard())
            return
        msg = "👥 Зареєстровані батьки:\n\n"
        for info in parents.values():
            msg += f"• {info['name']}\n  👤 {info.get('student') or '—'} | 👥 {info.get('group') or '—'}\n\n"
        send(uid, msg, chat_keyboard())
    elif text == "📣 Розіслати всім батькам":
        set_state(uid, "broadcast_msg")
        send(uid, "Введіть повідомлення для розсилки:", back_keyboard())
    elif text == "🔗 Прив'язати батька до учня":
        parents = list(db_get_parents().items())
        if not parents or not db_get_students():
            send(uid, "📭 Потрібен хоча б один зареєстрований батько і один учень.", chat_keyboard())
            return
        msg = "🔗 Оберіть батька (номер):\n\n"
        for i, (pid, info) in enumerate(parents, 1):
            now = f" → {info['student']}" if info.get("student") else ""
            msg += f"{i}. {info['name']}{now}\n"
        set_state(uid, "link_parent", {"pids": [p for p, _ in parents]})
        send(uid, msg, kb_of(("⬅️ Скасувати",)))
    else:
        send(uid, "Оберіть дію 👇", chat_keyboard())


@state_handler("link_parent")
@trainer_only
def link_parent(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, "chat_menu")
        send(uid, "Скасовано.", chat_keyboard())
        return
    pids = get_tmp(uid).get("pids", [])
    if not text.isdigit() or not (1 <= int(text) <= len(pids)):
        send(uid, f"Введіть номер від 1 до {len(pids)} або «Скасувати».")
        return
    pid = pids[int(text) - 1]
    students = db_get_students()
    msg = "👦 Оберіть учня (номер):\n\n"
    for i, s in enumerate(students, 1):
        msg += f"{i}. {s['name']} ({s.get('group', '—')})\n"
    set_state(uid, "link_student", {"pid": pid})
    send(uid, msg, kb_of(("⬅️ Скасувати",)))


@state_handler("link_student")
@trainer_only
def link_student(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, "chat_menu")
        send(uid, "Скасовано.", chat_keyboard())
        return
    students = db_get_students()
    if not text.isdigit() or not (1 <= int(text) <= len(students)):
        send(uid, f"Введіть номер від 1 до {len(students)} або «Скасувати».")
        return
    s = students[int(text) - 1]
    pid = get_tmp(uid).get("pid")
    ok = db_link_parent_to_student(pid, s["name"], s.get("group", ""), s.get("rank", ""))
    set_state(uid, "chat_menu")
    if not ok:
        send(uid, "❌ Не вдалося зберегти (проблема з базою).", chat_keyboard())
        return
    send(uid, f"✅ Батька прив'язано до учня {s['name']} ({s.get('group', '—')}).", chat_keyboard())
    try:
        bot.send_message(int(pid), f"✅ Тренер прив'язав вас до дитини: {s['name']}\n"
                                   f"👥 Група: {s.get('group', '—')}\nНатисніть /start, щоб оновити меню.")
    except Exception as e:
        logger.warning(f"Не вдалося повідомити батька {pid}: {e}")


@state_handler("broadcast_msg")
@trainer_only
def broadcast_message(message):
    uid, text = message.from_user.id, message.text or ""
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, chat_keyboard())
        set_state(uid, "chat_menu")
        return
    sent = failed = 0
    for pid in db_get_parents():
        try:
            bot.send_message(int(pid), f"📣 Від тренера:\n\n{text}")
            sent += 1
            time.sleep(0.05)
        except Exception:
            failed += 1
    set_state(uid, "chat_menu")
    send(uid, f"✅ Розсилку завершено!\n📨 Надіслано: {sent}\n❌ Не вдалося: {failed}", chat_keyboard())


# ─────────────────────────────────────────────
# ВІДВІДУВАНІСТЬ
# ─────────────────────────────────────────────
@state_handler("attendance_menu")
@trainer_only
def attendance_menu(message):
    uid, text = message.from_user.id, message.text
    if text == "⬅️ Головне меню":
        go_main(uid)
        return
    if not ensure_db():
        db_down(uid, attendance_keyboard())
        return

    if text == "📝 Відмітити відвідуваність":
        students = db_get_students()
        if not students:
            send(uid, "📭 Спочатку додайте учнів.", attendance_keyboard())
            return
        groups = sorted({s.get("group", "—") for s in students})
        msg = "📝 Оберіть групу (номер):\n\n0. Усі учні\n"
        for i, g in enumerate(groups, 1):
            msg += f"{i}. {g}\n"
        set_state(uid, "attendance_group", {"groups": groups})
        send(uid, msg, kb_of(("⬅️ Скасувати",)))

    elif text == "📊 Статистика відвідуваності":
        attendance = db_get_attendance()
        if not attendance:
            send(uid, "📭 Даних ще немає.", attendance_keyboard())
            return
        stats = {}
        for rec in attendance.values():
            for n in rec.get("present", []):
                stats.setdefault(n, {"p": 0, "a": 0})["p"] += 1
            for n in rec.get("absent", []):
                stats.setdefault(n, {"p": 0, "a": 0})["a"] += 1
        msg = "📊 Статистика відвідуваності:\n\n"
        for n, d in sorted(stats.items()):
            total = d["p"] + d["a"]
            pct = round(d["p"] / total * 100) if total else 0
            msg += f"👤 {n}\n   ✅ {d['p']} | ❌ {d['a']} | 📊 {pct}%\n\n"
        send(uid, msg, attendance_keyboard())

    elif text == "📋 Журнал за датою":
        attendance = db_get_attendance()
        if not attendance:
            send(uid, "📭 Даних ще немає.", attendance_keyboard())
            return
        recs = sorted(attendance.values(), key=lambda r: r.get("ts", 0), reverse=True)[:10]
        msg = "📋 Журнал відвідуваності (останні 10):\n\n"
        for r in recs:
            present = ", ".join(r.get("present", [])) or "—"
            absent = ", ".join(r.get("absent", [])) or "—"
            grp = r.get("group") or "усі"
            msg += f"📅 {r.get('date', r['key'])} | 👥 {grp}\n✅ {present}\n❌ {absent}\n\n"
        send(uid, msg, attendance_keyboard())
    else:
        send(uid, "Оберіть дію 👇", attendance_keyboard())


@state_handler("attendance_group")
@trainer_only
def attendance_group(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, "attendance_menu")
        send(uid, "Скасовано.", attendance_keyboard())
        return
    groups = get_tmp(uid).get("groups", [])
    if not text.isdigit() or not (0 <= int(text) <= len(groups)):
        send(uid, f"Введіть номер від 0 до {len(groups)} або «Скасувати».")
        return
    group = "" if int(text) == 0 else groups[int(text) - 1]
    students = [s for s in db_get_students() if not group or s.get("group") == group]
    names = [s["name"] for s in students]
    if not names:
        set_state(uid, "attendance_menu")
        send(uid, "У цій групі немає учнів.", attendance_keyboard())
        return
    msg = f"📝 Відвідуваність на {datetime.now().strftime('%d.%m.%Y')}"
    msg += f" ({group})\n\n" if group else "\n\n"
    for i, n in enumerate(names, 1):
        msg += f"{i}. {n}\n"
    msg += ("\nВведіть <b>номери ВІДСУТНІХ</b> через кому (наприклад: 2, 5).\n"
            "Якщо всі присутні — введіть 0.")
    set_state(uid, "attendance_mark", {"group": group, "names": names})
    send(uid, msg, kb_of(("⬅️ Скасувати",)), parse_mode="HTML")


@state_handler("attendance_mark")
@trainer_only
def attendance_mark(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Скасувати", "⬅️ Головне меню"):
        set_state(uid, "attendance_menu")
        send(uid, "Скасовано.", attendance_keyboard())
        return
    tmp = get_tmp(uid)
    names, group = tmp.get("names", []), tmp.get("group", "")
    try:
        nums = {int(x) for x in text.replace(";", ",").replace(" ", ",").split(",") if x.strip() != ""}
    except ValueError:
        send(uid, "Введіть лише номери через кому (наприклад: 2, 5) або 0, якщо всі присутні.")
        return
    nums.discard(0)
    if any(n < 1 or n > len(names) for n in nums):
        send(uid, f"Номери мають бути від 1 до {len(names)}.")
        return
    absent = [names[n - 1] for n in sorted(nums)]
    present = [n for n in names if n not in absent]
    today = datetime.now().strftime("%d.%m.%Y")
    ok = db_save_attendance(f"{today}|{group or 'all'}", {
        "date": today, "group": group, "present": present, "absent": absent, "ts": time.time()})
    set_state(uid, "attendance_menu")
    if not ok:
        send(uid, "❌ Не вдалося зберегти (проблема з базою). Спробуйте ще раз.", attendance_keyboard())
        return
    send(uid, f"✅ Збережено за {today}\n✔️ Присутні: {len(present)}\n"
              f"❌ Відсутні: {len(absent)}" + (f" ({', '.join(absent)})" if absent else ""),
         attendance_keyboard())


# ─────────────────────────────────────────────
# КНИЖКОВІ ДЗ: сторінки з книг → групи за рівнями за розкладом
# ─────────────────────────────────────────────
HW_DEFAULT_LEVELS = [("4", "4 розряд"), ("3", "3 розряд"), ("2", "2 розряд"), ("1", "1 розряд")]
HW_WINDOW_SEC = 6 * 3600          # наздоганяємо пропущену розсилку лише 6 годин
HW_MAX_ZIP = 20 * 1024 * 1024     # ліміт Telegram на завантаження файлу ботом

B_SEND, B_TEST = "▶️ Надіслати зараз", "🧪 Надіслати мені"
B_SKIP, B_PREV = "⏭ Пропустити сторінку", "↩️ Сторінка назад"
B_SETP, B_UP = "📍 Вказати сторінку", "📤 Завантажити книгу"
B_TOGGLE, B_TIME = "⏯ Пауза / Пуск", "🕒 Дні й час"
B_FMT, B_BIND = "🖼 Фото / файл", "👥 Прив'язка групи"
B_CHATID, B_CLEAR = "🔢 Ввести ID чату", "🗑 Очистити книгу"
B_LEVELS, B_DONE = "⬅️ До рівнів", "✅ Готово"
B_MODE, B_PARENTS, B_WHO = "📨 Кому надсилати", "👨‍👩‍👦 Батькам теж", "👤 Хто підключений"


def now_local() -> datetime:
    """Київський час (Render працює в UTC). Є запасний розрахунок літнього часу."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Kyiv")).replace(tzinfo=None)
    except Exception:
        from datetime import timedelta, timezone
        u = datetime.now(timezone.utc).replace(tzinfo=None)

        def last_sunday(y, m):
            d = datetime(y, m, 31, 1)
            while d.weekday() != 6:
                d -= timedelta(days=1)
            return d
        summer = last_sunday(u.year, 3) <= u < last_sunday(u.year, 10)
        return u + timedelta(hours=3 if summer else 2)


def hw_new_level(key: str, title: str) -> dict:
    return {"key": key, "title": title, "tag": f"#{key}розряд", "chat_id": None, "total": 0, "next": 1,
            "days": [0, 2, 4], "time": "17:00", "active": False, "as_doc": False, "last_sent": "", "err_day": "",
            "mode": "group", "to_parents": False}


def hw_levels() -> list:
    if not ensure_db():
        return []
    try:
        docs = {d["key"]: d for d in mdb["hw_levels"].find({}, {"_id": 0})}
        out = []
        for key, title in HW_DEFAULT_LEVELS:
            d = docs.get(key)
            if not d:
                d = hw_new_level(key, title)
                mdb["hw_levels"].insert_one(deepcopy(d))
            out.append(d)
        return out
    except Exception as e:
        _mark_db_failed(e, "hw_levels")
        return []


def hw_level(key: str):
    for d in hw_levels():
        if d["key"] == key:
            return d
    return None


def hw_update(key: str, **fields) -> bool:
    if not ensure_db():
        return False
    try:
        mdb["hw_levels"].update_one({"key": key}, {"$set": fields})
        return True
    except Exception as e:
        _mark_db_failed(e, "hw_update")
        return False


def hw_total_pages(key: str) -> int:
    try:
        top = mdb["hw_pages"].find_one({"level": key}, {"page": 1, "_id": 0}, sort=[("page", -1)])
        return int(top["page"]) if top else 0
    except Exception as e:
        _mark_db_failed(e, "hw_total")
        return 0


def hw_days_text(days) -> str:
    return ", ".join(DAYS[i] for i in sorted(days)) if days else "—"


def hw_status_text(d: dict) -> str:
    ready = hw_cfg_ready(d) and d.get("total", 0) > 0
    if d.get("active") and ready:
        state = "🟢 розсилка увімкнена"
    elif d.get("active"):
        state = "🟡 увімкнена, але немає отримувачів або книги"
    else:
        state = "⏸ на паузі"
    nxt = d.get("next", 1)
    left = max(d.get("total", 0) - nxt + 1, 0)
    return (f"📖 {d['title']}\n"
            f"📚 Сторінок у книзі: {d.get('total', 0)}\n"
            f"➡️ Наступна сторінка: {nxt} (залишилось {left})\n"
            f"📨 Кому: {HW_MODES.get(d.get('mode', 'group'))}"
            f"{' (+ батькам)' if d.get('to_parents') and d.get('mode', 'group') != 'group' else ''}\n"
            f"👥 Група: {'прив’язана ✅' if d.get('chat_id') else 'не прив’язана ❌'}\n"
            f"👤 Підключено учнів: {len(hw_recipients({**d, 'to_parents': False}))}\n"
            f"🗓 {hw_days_text(d.get('days', []))} о {d.get('time', '17:00')}\n"
            f"🖼 Формат: {'файл (без стиснення)' if d.get('as_doc') else 'фото'}\n"
            f"{state}")


def hw_caption(d: dict, page: int) -> str:
    return (f"♟️ Домашнє завдання — {d['title']}\n"
            f"📖 Сторінка {page} з {d.get('total', 0)}\n"
            f"🎯 Знайди хід\n"
            f"{d.get('tag', '')} #шахиДЗ")



HW_MODES = {"group": "👥 у групу", "personal": "👤 кожному особисто", "both": "👥+👤 і в групу, і особисто"}


def hw_level_of(rank: str):
    """'3 розряд', '3', 'ІІІ' → '3'. Повертає ключ рівня або None."""
    s = str(rank or "").strip().lower()
    m = re.search(r"(?<!\d)([1-4])(?!\d)", s)
    if m:
        return m.group(1)
    roman = {"iv": "4", "іv": "4", "iii": "3", "ііі": "3", "ii": "2", "іі": "2"}
    for k, v in roman.items():
        if re.search(rf"(?<![a-zа-яіїє]){k}(?![a-zа-яіїє])", s):
            return v
    return None


def _norm_name(s: str) -> str:
    return " ".join(str(s or "").lower().split())


def hw_recipients(d: dict) -> dict:
    """uid → підпис (ім'я учня) для особистої розсилки рівня."""
    out = {}
    key = d["key"]
    try:
        for uid_, info in db_get_student_users().items():
            if hw_level_of(info.get("rank")) == key:
                out[uid_] = info.get("student_name") or info.get("name") or uid_
        if d.get("to_parents"):
            for pid, info in db_get_parents().items():
                if info.get("student") and hw_level_of(info.get("rank")) == key and pid not in out:
                    out[pid] = f"батьки: {info['student']}"
    except Exception as e:
        logger.error(f"hw_recipients: {e}")
    return out


def hw_roster(d: dict):
    """(підключені імена, не підключені імена, учні без розпізнаного розряду) для рівня."""
    key = d["key"]
    users = {_norm_name(i.get("student_name")) for i in db_get_student_users().values()}
    ok, miss, unk = [], [], 0
    for s in db_get_students():
        lvl = hw_level_of(s.get("rank"))
        if lvl is None:
            unk += 1
        elif lvl == key:
            (ok if _norm_name(s["name"]) in users else miss).append(s["name"])
    return ok, miss, unk


def hw_cfg_ready(d: dict) -> bool:
    mode = d.get("mode", "group")
    if mode == "group":
        return bool(d.get("chat_id"))
    return bool(d.get("chat_id")) or bool(hw_recipients(d))

def hw_alert(text: str):
    if TRAINER_ID:
        try:
            bot.send_message(TRAINER_ID, text)
        except Exception as e:
            logger.error(f"hw_alert: {e}")


def hw_send_page(d: dict, page: int, chat_id) -> bool:
    doc = mdb["hw_pages"].find_one({"level": d["key"], "page": page})
    if not doc:
        return False
    data = bytes(doc["data"])
    cap = hw_caption(d, page)
    if d.get("as_doc"):
        f = io.BytesIO(data)
        f.name = f"{d['key']}_page_{page:03d}.jpg"
        bot.send_document(chat_id, f, caption=cap)
    else:
        bot.send_photo(chat_id, io.BytesIO(data), caption=cap)
    return True


def hw_resolve_page(key: str, page: int):
    """Номер наявної сторінки: сама page або найближча наступна. None, якщо далі нічого немає."""
    if mdb["hw_pages"].find_one({"level": key, "page": page}, {"_id": 1}):
        return page
    nxt = mdb["hw_pages"].find_one({"level": key, "page": {"$gt": page}}, {"page": 1, "_id": 0}, sort=[("page", 1)])
    return int(nxt["page"]) if nxt else None


def hw_send_next(d: dict, now: datetime = None) -> str:
    """Надсилає наступну сторінку отримувачам рівня. Повертає 'ok' | 'finished' | 'error'."""
    now = now or now_local()
    key, page, total = d["key"], int(d.get("next", 1)), int(d.get("total", 0))
    if page > total:
        hw_update(key, active=False)
        hw_alert(f"📕 {d['title']}: книгу закінчено, розсилку вимкнено. Завантажте нову книгу.")
        return "finished"
    today = now.strftime("%Y-%m-%d")
    mode = d.get("mode", "group")
    try:
        real = hw_resolve_page(key, page)
        if real is None:
            hw_update(key, active=False)
            hw_alert(f"📕 {d['title']}: далі сторінок немає, розсилку вимкнено.")
            return "finished"
        page = real
        targets = []          # (chat_id, підпис, чи_група)
        if mode in ("group", "both") and d.get("chat_id"):
            targets.append((d["chat_id"], "група", True))
        if mode in ("personal", "both"):
            for uid_, label in hw_recipients(d).items():
                try:
                    targets.append((int(uid_), label, False))
                except ValueError:
                    pass
        if not targets:
            raise RuntimeError("немає отримувачів (група не прив’язана й жоден учень не підключений)")
        sent, failed = 0, []
        for cid, label, is_group in targets:
            try:
                hw_send_page(d, page, cid)
                sent += 1
            except Exception as e:
                logger.error(f"hw_send {key} → {label}: {e}")
                failed.append(f"{label} ({str(e)[:60]})")
            if not is_group:
                time.sleep(0.05)
        if sent == 0:
            raise RuntimeError("; ".join(failed[:5]) or "нікому не надіслано")
    except Exception as e:
        logger.error(f"hw_send {key}: {e}")
        if d.get("err_day") != today:
            hw_update(key, err_day=today)
            hw_alert(f"⚠️ {d['title']}: не вдалося надіслати сторінку {page}.\n"
                     f"Перевірте групу/учнів і права бота.\nПомилка: {e}")
        return "error"
    hw_update(key, next=page + 1, last_sent=today, err_day="")
    if failed:
        hw_alert(f"⚠️ {d['title']}, сторінка {page}: доставлено {sent} з {len(targets)}.\n"
                 f"Не доставлено ({len(failed)}): " + "; ".join(failed[:15]) +
                 "\nЗазвичай це означає, що людина заблокувала бота.")
    if page >= total:
        hw_alert(f"📕 {d['title']}: надіслано останню сторінку книги ({page}). Далі розсилка вимкнеться.")
    return "ok"


def hw_tick(now: datetime = None) -> list:
    """Один прохід планувальника. Повертає список (рівень, результат) для тестів."""
    now = now or now_local()
    results = []
    if not ensure_db():
        return results
    today = now.strftime("%Y-%m-%d")
    for d in hw_levels():
        if not d.get("active") or d.get("total", 0) < 1 or not hw_cfg_ready(d):
            continue
        if now.weekday() not in d.get("days", []) or d.get("last_sent") == today:
            continue
        try:
            hh, mm = [int(x) for x in str(d.get("time", "17:00")).split(":")]
        except Exception:
            hh, mm = 17, 0
        delta = (now - now.replace(hour=hh, minute=mm, second=0, microsecond=0)).total_seconds()
        if 0 <= delta <= HW_WINDOW_SEC:
            results.append((d["key"], hw_send_next(d, now)))
    return results


def hw_scheduler_loop():
    logger.info("🕒 Планувальник ДЗ запущено")
    while True:
        try:
            hw_tick()
        except Exception as e:
            logger.error(f"hw_scheduler: {e}")
        time.sleep(30)


def hw_parse_schedule(text: str):
    """'пн ср пт 17:00' → ([0,2,4], '17:00'). Повертає (days|None, time|None)."""
    names = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "нд": 6}
    days = []
    for tok in re.findall(r"[А-Яа-яІіЇїЄє]{2}", (text or "").lower()):
        if tok in names and names[tok] not in days:
            days.append(names[tok])
    m = re.search(r"\b([01]?\d|2[0-3])\s*[:.]\s*([0-5]\d)\b", text or "")
    t = f"{int(m.group(1)):02d}:{m.group(2)}" if m else None
    if not t:
        m2 = re.search(r"\b([01]?\d|2[0-3])\s*(?:год|г)?\s*$", (text or "").strip().lower())
        if m2:
            t = f"{int(m2.group(1)):02d}:00"
    return (sorted(days) or None), t


def hw_parse_zip(data: bytes):
    """ZIP зі сторінками → список (номер, байти). Номер береться з назви файлу."""
    import zipfile
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            base = os.path.basename(info.filename)
            if not re.search(r"\.(jpe?g|png|webp)$", base, re.I) or base.startswith("."):
                continue
            m = re.search(r"(\d+)", base)
            if not m:
                continue
            if info.file_size > 9 * 1024 * 1024:
                continue
            b = z.read(info)
            if not (b[:3] == b"\xff\xd8\xff" or b[:8] == b"\x89PNG\r\n\x1a\n" or b[8:12] == b"WEBP"):
                continue
            out.append((int(m.group(1)), b))
    if len(out) > 3000:
        raise ValueError("У архіві забагато сторінок (максимум 3000).")
    return out


def hw_store_pages(key: str, pages: list) -> int:
    from bson import Binary
    col = mdb["hw_pages"]
    for n, b in pages:
        col.replace_one({"level": key, "page": n},
                        {"level": key, "page": n, "data": Binary(b)}, upsert=True)
    return len(pages)


def hw_menu_keyboard():
    t = [t for _, t in HW_DEFAULT_LEVELS]
    return kb_of((t[0], t[1]), (t[2], t[3]), ("📊 Статус усіх", "⬅️ Назад"))


def hw_level_keyboard():
    return kb_of((B_SEND, B_TEST), (B_SKIP, B_PREV), (B_SETP, B_UP), (B_TOGGLE, B_TIME),
                 (B_MODE, B_PARENTS), (B_WHO, B_FMT), (B_BIND, B_CLEAR), (B_LEVELS,))


def hw_show_level(uid, key, prefix=""):
    d = hw_level(key)
    if not d:
        db_down(uid, hw_menu_keyboard())
        return
    set_state(uid, "hw_level", {"key": key})
    send(uid, (prefix + "\n\n" if prefix else "") + hw_status_text(d), hw_level_keyboard())


@bot.message_handler(commands=["hw_bind"])
def hw_bind_cmd(message):
    """Команда в групі: /hw_bind 4 — прив’язує групу до рівня «4 розряд». Лише тренер."""
    try:
        if not message.from_user or not is_trainer(message.from_user.id):
            return
        parts = (message.text or "").split()
        key = parts[1].strip() if len(parts) > 1 else ""
        keys = [k for k, _ in HW_DEFAULT_LEVELS]
        if message.chat.type == "private":
            bot.send_message(message.chat.id, "Цю команду пишіть у групі, куди бот має надсилати завдання. "
                                              "Приклад: /hw_bind 4")
            return
        if key not in keys:
            bot.send_message(message.chat.id, f"Вкажіть рівень: {', '.join('/hw_bind ' + k for k in keys)}")
            return
        if not ensure_db() or not hw_level(key):
            bot.send_message(message.chat.id, "⚠️ База даних недоступна, спробуйте за хвилину.")
            return
        hw_update(key, chat_id=message.chat.id)
        title = dict(HW_DEFAULT_LEVELS)[key]
        bot.send_message(message.chat.id, f"✅ Групу прив’язано до рівня «{title}». Сюди надходитимуть домашні завдання.")
        hw_alert(f"✅ Групу «{message.chat.title}» прив’язано до рівня «{title}».")
    except Exception as e:
        logger.exception(f"hw_bind: {e}")


@state_handler("hw_menu")
@trainer_only
def hw_menu_handler(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    if text in ("⬅️ Назад", "⬅️ Головне меню"):
        set_state(uid, "homework_menu")
        send(uid, "📚 Домашні завдання:", homework_keyboard())
        return
    levels = hw_levels()
    if not levels:
        db_down(uid, hw_menu_keyboard())
        return
    if text == "📊 Статус усіх":
        send(uid, "\n\n".join(hw_status_text(d) for d in levels), hw_menu_keyboard())
        return
    d = next((x for x in levels if x["title"] == text), None)
    if d:
        hw_show_level(uid, d["key"])
    else:
        send(uid, "Оберіть рівень 👇", hw_menu_keyboard())


@state_handler("hw_level")
@trainer_only
def hw_level_handler(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if text in (B_LEVELS, "⬅️ Головне меню"):
        set_state(uid, "hw_menu")
        send(uid, "📖 Оберіть рівень:", hw_menu_keyboard())
        return
    d = hw_level(key) if key else None
    if not d:
        send(uid, "⚠️ База даних недоступна або рівень не знайдено.", hw_menu_keyboard())
        set_state(uid, "hw_menu")
        return
    if text == B_SEND:
        if not hw_cfg_ready(d):
            hw_show_level(uid, key, "❌ Немає отримувачів: прив’яжіть групу або дочекайтесь, поки учні підключаться.")
        elif d.get("total", 0) < 1:
            hw_show_level(uid, key, "❌ Спершу завантажте книгу.")
        else:
            res = hw_send_next(d)
            d2 = hw_level(key)
            hw_show_level(uid, key, {"ok": "✅ Сторінку надіслано.", "finished": "📕 Книгу закінчено.",
                                     "error": "❌ Не вдалося надіслати (деталі вище)."}[res]
                          if d2 else "")
    elif text == B_TEST:
        page = int(d.get("next", 1))
        try:
            if not hw_send_page(d, page, uid):
                hw_show_level(uid, key, f"❌ Сторінки {page} немає в базі.")
                return
            hw_show_level(uid, key, f"🧪 Це сторінка {page}. У групу нічого не надіслано, лічильник не змінився.")
        except Exception as e:
            hw_show_level(uid, key, f"❌ Помилка: {e}")
    elif text == B_SKIP:
        hw_update(key, next=int(d.get("next", 1)) + 1)
        hw_show_level(uid, key, "⏭ Сторінку пропущено.")
    elif text == B_PREV:
        hw_update(key, next=max(1, int(d.get("next", 1)) - 1))
        hw_show_level(uid, key, "↩️ Повернулись на сторінку назад.")
    elif text == B_SETP:
        set_state(uid, "hw_setpage", {"key": key})
        send(uid, f"Введіть номер сторінки, з якої продовжити (1–{d.get('total', 0)}):", kb_of(("⬅️ Скасувати",)))
    elif text == B_UP:
        set_state(uid, "hw_upload", {"key": key, "added": 0})
        send(uid, "📤 Надішліть ZIP-архів зі сторінками книги (саме як документ, до 20 МБ).\n"
                  "Номер сторінки береться з назви файлу: 001.jpg, 002.jpg…\n"
                  "Якщо книга велика, надсилайте частинами по черзі, а потім натисніть «✅ Готово».\n"
                  "Підготувати ZIP допоможе скрипт prepare_book.py.", kb_of((B_DONE,), ("⬅️ Скасувати",)))
    elif text == B_TOGGLE:
        if not d.get("active"):
            if not hw_cfg_ready(d) or d.get("total", 0) < 1:
                hw_show_level(uid, key, "❌ Щоб увімкнути, потрібні отримувачі (група або підключені учні) і книга.")
                return
            hw_update(key, active=True)
            hw_show_level(uid, key, "🟢 Розсилку увімкнено.")
        else:
            hw_update(key, active=False)
            hw_show_level(uid, key, "⏸ Розсилку призупинено.")
    elif text == B_TIME:
        set_state(uid, "hw_schedule", {"key": key})
        send(uid, "Введіть дні й час за київським часом, наприклад:\n<b>пн ср пт 17:00</b>\n"
                  "Можна лише дні або лише час.", kb_of(("⬅️ Скасувати",)), parse_mode="HTML")
    elif text == B_MODE:
        order = ["group", "personal", "both"]
        nxt = order[(order.index(d.get("mode", "group")) + 1) % 3]
        hw_update(key, mode=nxt)
        hw_show_level(uid, key, f"📨 Тепер: {HW_MODES[nxt]}")
    elif text == B_PARENTS:
        hw_update(key, to_parents=not d.get("to_parents"))
        hw_show_level(uid, key, "👨‍👩‍👦 Батькам теж: " + ("так (лише прив’язаним до дитини)" if not d.get("to_parents") else "ні") +
                      ("\nУвага: діє лише в режимі «особисто» або «і в групу, і особисто»." if d.get("mode", "group") == "group" and not d.get("to_parents") else ""))
    elif text == B_WHO:
        ok, miss, unk = hw_roster(d)
        me = ""
        try:
            me = "@" + bot.get_me().username
        except Exception:
            pass
        msg = f"👤 {d['title']}\n✅ Підключено: {len(ok)}\n❌ Ще не підключені: {len(miss)}\n"
        if miss:
            msg += "\n" + "\n".join(f"• {n}" for n in miss[:60])
            if len(miss) > 60:
                msg += f"\n… і ще {len(miss) - 60}"
            msg += (f"\n\nЩоб підключитись, учень відкриває {me}, натискає Start, обирає «Я учень» "
                    f"і вводить свій номер телефону з таблиці.")
        if unk:
            msg += f"\n\n⚠️ У {unk} учнів розряд не розпізнано (потрібне число 1–4 у колонці «Розряд»)."
        hw_show_level(uid, key, msg)
    elif text == B_FMT:
        hw_update(key, as_doc=not d.get("as_doc"))
        hw_show_level(uid, key, "🖼 Формат змінено.")
    elif text == B_BIND:
        set_state(uid, "hw_bind_help", {"key": key})
        me = ""
        try:
            me = "@" + bot.get_me().username
        except Exception:
            pass
        send(uid, f"👥 Як прив’язати групу до рівня «{d['title']}»:\n\n"
                  f"1) Додайте бота {me} до потрібної групи.\n"
                  f"2) У групі напишіть команду:\n/hw_bind {key}\n\n"
                  f"Бот підтвердить прив’язку. Команду приймає лише від тренера.\n"
                  f"Якщо знаєте ID чату, його можна ввести вручну.",
             kb_of((B_CHATID,), ("⬅️ Назад до рівня",)))
    elif text == B_CLEAR:
        set_state(uid, "hw_clear", {"key": key})
        send(uid, f"Видалити всі {d.get('total', 0)} сторінок книги «{d['title']}» з бази?\nНапишіть слово ТАК для підтвердження.",
             kb_of(("⬅️ Скасувати",)))
    else:
        send(uid, "Оберіть дію 👇", hw_level_keyboard())


@state_handler("hw_bind_help")
@trainer_only
def hw_bind_help(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if text == B_CHATID:
        set_state(uid, "hw_chatid", {"key": key})
        send(uid, "Введіть ID чату (число, для груп воно від’ємне, наприклад -1001234567890):", kb_of(("⬅️ Скасувати",)))
    else:
        hw_show_level(uid, key)


@state_handler("hw_chatid")
@trainer_only
def hw_chatid(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if re.fullmatch(r"-?\d{5,}", text):
        hw_update(key, chat_id=int(text))
        hw_show_level(uid, key, "✅ ID чату збережено.")
    else:
        hw_show_level(uid, key, "Скасовано." if text.startswith("⬅️") else "❌ Це не схоже на ID чату.")


@state_handler("hw_setpage")
@trainer_only
def hw_setpage(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    d = hw_level(key)
    if text.isdigit() and d and 1 <= int(text) <= max(d.get("total", 0), 1):
        hw_update(key, next=int(text))
        hw_show_level(uid, key, f"📍 Наступною буде сторінка {int(text)}.")
    else:
        hw_show_level(uid, key, "Скасовано." if text.startswith("⬅️") else "❌ Введіть число в межах книги.")


@state_handler("hw_schedule")
@trainer_only
def hw_schedule(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if text.startswith("⬅️"):
        hw_show_level(uid, key, "Скасовано.")
        return
    days, t = hw_parse_schedule(text)
    if not days and not t:
        send(uid, "❌ Не розпізнав. Приклад: пн ср пт 17:00", kb_of(("⬅️ Скасувати",)))
        return
    upd = {}
    if days:
        upd["days"] = days
    if t:
        upd["time"] = t
    hw_update(key, **upd)
    hw_show_level(uid, key, "✅ Розклад збережено.")


@state_handler("hw_clear")
@trainer_only
def hw_clear(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if text.upper() == "ТАК":
        try:
            mdb["hw_pages"].delete_many({"level": key})
            hw_update(key, total=0, next=1, active=False)
            hw_show_level(uid, key, "🗑 Книгу видалено.")
        except Exception as e:
            _mark_db_failed(e, "hw_clear")
            db_down(uid, hw_level_keyboard())
    else:
        hw_show_level(uid, key, "Скасовано.")


@state_handler("hw_upload")
@trainer_only
def hw_upload_prompt(message):
    uid, text = message.from_user.id, (message.text or "").strip()
    key = get_tmp(uid).get("key")
    if text == B_DONE or text.startswith("⬅️"):
        hw_show_level(uid, key, "✅ Завантаження завершено." if text == B_DONE else "Скасовано.")
        return
    send(uid, "Надішліть ZIP як документ або натисніть «✅ Готово».", kb_of((B_DONE,), ("⬅️ Скасувати",)))


def hw_receive_zip(message):
    uid = message.from_user.id
    key = get_tmp(uid).get("key")
    doc = message.document
    if not (doc.file_name or "").lower().endswith(".zip"):
        send(uid, "❌ Потрібен ZIP-архів зі сторінками (JPG/PNG).")
        return
    if doc.file_size and doc.file_size > HW_MAX_ZIP:
        send(uid, "❌ Файл більший за 20 МБ — Telegram не дозволяє боту його завантажити. "
                  "Розділіть книгу на частини (prepare_book.py робить це сам).")
        return
    if not ensure_db():
        db_down(uid)
        return
    try:
        data = bot.download_file(bot.get_file(doc.file_id).file_path)
        pages = hw_parse_zip(data)
        if not pages:
            send(uid, "❌ В архіві немає зображень з номером у назві (приклад: 001.jpg).")
            return
        n = hw_store_pages(key, pages)
        total = hw_total_pages(key)
        hw_update(key, total=total)
        tmp = get_tmp(uid)
        added = int(tmp.get("added", 0)) + n
        set_state(uid, "hw_upload", {"key": key, "added": added})
        send(uid, f"✅ Додано сторінок: {n} (у цій сесії {added}). Усього в книзі: {total}.\n"
                  f"Надішліть наступну частину або натисніть «✅ Готово».", kb_of((B_DONE,), ("⬅️ Скасувати",)))
    except Exception as e:
        logger.exception(f"hw_receive_zip: {e}")
        send(uid, f"❌ Не вдалося обробити архів: {e}")


# ─────────────────────────────────────────────
# ЗАГАЛЬНИЙ РОУТЕР (останній обробник)
# ─────────────────────────────────────────────
@bot.message_handler(func=lambda m: True)
def router(message):
    if message.chat.type != "private":
        return
    uid = message.from_user.id
    try:
        state = get_state(uid)
        handler = STATE_HANDLERS.get(state)
        if handler is None:
            start(message)  # невідомий/втрачений стан → відновлюємо за роллю
            return
        handler(message)
    except Exception as e:
        logger.exception(f"Помилка обробки повідомлення від {uid}: {e}")
        try:
            bot.send_message(uid, "⚠️ Щось пішло не так. Натисніть /start, щоб повернутись у меню.")
        except Exception:
            pass


# ─────────────────────────────────────────────
# ЗАПУСК
# ─────────────────────────────────────────────
def main():
    logger.info("♟️ Запуск Chess Trainer Bot v5.8")

    # 1. Health-сервер першим — Render чекає відкритий порт
    try:
        start_health_server()
        time.sleep(1)
    except Exception as e:
        logger.error(f"❌ Health server: {e}")

    # 2. MongoDB — не блокує старт; далі підхопить watchdog
    init_mongo()
    threading.Thread(target=db_watchdog_loop, daemon=True).start()
    threading.Thread(target=self_ping_loop, daemon=True).start()
    threading.Thread(target=hw_scheduler_loop, daemon=True).start()

    # 3. Токен
    if not BOT_TOKEN:
        logger.error("❌ BOT_TOKEN не задано. Бот не може працювати (health-сервер лишається).")
        while True:
            time.sleep(3600)

    logger.info(f"✅ Тренер ID: {TRAINER_ID}")

    # 4. Знімаємо вебхук, якщо раптом був
    try:
        bot.remove_webhook()
    except Exception as e:
        logger.warning(f"remove_webhook: {e}")

    # 5. Polling з автоперезапуском
    while True:
        try:
            logger.info("🔄 Запуск polling...")
            bot.polling(none_stop=True, interval=0.5, timeout=30)
        except Exception as e:
            msg = str(e)
            if "409" in msg:
                logger.error("❌ 409 Conflict: десь запущена ще одна копія бота (старий деплой / локальний запуск). "
                             "Вимкніть дублікат.")
            else:
                logger.error(f"❌ Помилка polling: {e}")
            logger.info("⏳ Перезапуск через 10 секунд...")
            time.sleep(10)


if __name__ == "__main__":
    main()
