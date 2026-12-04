"""Aksesuar do'koni boti. Hammasi bitta faylda: baza, AI, sotuv, hisobot, sozlamalar."""
import asyncio
import difflib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup, default_state
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

# ============================ RAILWAY VARIABLES ============================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_ID", ""))}  # super admin(lar)
DB_PATH = os.getenv("DB_PATH", "shop.db")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "5"))  # Toshkent = UTC+5

# ============================ UMUMIY ============================
ROLE_NAMES = {"owner": "Super admin", "admin": "Admin", "seller": "Sotuvchi"}
PERMS = {
    "sell": "Sotish",
    "add": "Tovar qo'shish va kirim",
    "cost": "Kelish narxi va foydani ko'rish",
    "reports": "Hisobotlar",
    "expense": "Xarajat qo'shish",
    "recv": "Avto hisobot va ogohlantirish olish",
    "ai": "AI maslahat",
}
DEFAULT_PERMS = {"admin": list(PERMS), "seller": ["sell"]}
OWNER_PERMS = set(PERMS) | {"manage"}

# sozlamalar: kalit -> (nomi, boshlang'ich qiymat)
SET = {
    "pct_fast": ("Tez ketadigan tovar: minimal ustama %", 5),
    "pct_mid": ("O'rtacha tovar: minimal ustama %", 10),
    "pct_slow": ("Sekin tovar: minimal ustama %", 15),
    "fast_n": ("'Tez ketadi' chegarasi (30 kunda dona)", 5),
    "low_stock": ("Kam qoldiq chegarasi (dona)", 3),
    "bonus_target": ("Bonus uchun kunlik savdo (so'm)", 2000000),
    "bonus_pct": ("Bonus foizi (savdodan %)", 3),
    "partner_pct": ("Hamkor ulushi (%)", 50),
    "seller_salary": ("Sotuvchi oyligi (oyiga, 0 = yo'q)", 0),
    "report_hour": ("Kunlik hisobot soati (0-23)", 21),
    "ai_on": ("AI yoqilgan (1 = ha, 0 = yo'q)", 1),
}
SAL_MULT = {"day": 1 / 30, "week": 7 / 30, "month": 1, "prevmonth": 1, "year": 12}

BTN_PRODUCTS = "📦 Tovarlar"
BTN_MY = "💰 Mening savdom"
BTN_ADD = "➕ Tovar qo'shish"
BTN_RESTOCK = "📥 Kirim"
BTN_EXPENSE = "💸 Xarajat"
BTN_REPORTS = "📊 Hisobotlar"
BTN_AI = "🤖 AI maslahat"
BTN_USERS = "👥 Foydalanuvchilar"
BTN_SETTINGS = "⚙️ Sozlamalar"
BTN_DB = "💾 Baza"


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=TZ_OFFSET)


def ts(dt: datetime = None) -> str:
    return (dt or now()).strftime("%Y-%m-%d %H:%M:%S")


def money(n) -> str:
    return f"{int(n):,}".replace(",", " ") + " so'm"


def parse_amount(text: str):
    """Summani o'qiydi. 35 -> 35 000 (kam kiritilsa o'zi to'g'rlaydi). (qiymat, to'g'rlandimi)"""
    t = (text or "").lower().replace(" ", "").replace(",", ".")
    mult = 1
    for suf in ("mln", "ming", "min", "k"):
        if t.endswith(suf):
            t = t[: -len(suf)]
            mult = 1_000_000 if suf == "mln" else 1000
            break
    if t.count(".") > 1:
        t = t.replace(".", "")
    try:
        v = int(round(float(t) * mult))
    except ValueError:
        return None, False
    if v < 0:
        return None, False
    if 0 < v < 1000:
        return v * 1000, True
    return v, False


def fix_money(v) -> int:
    v = int(v)
    return v * 1000 if 0 < v < 1000 else v


# ============================ BAZA ============================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, name TEXT, role TEXT NOT NULL, perms TEXT);
CREATE TABLE IF NOT EXISTS codes(code TEXT PRIMARY KEY, role TEXT NOT NULL, used_by INTEGER);
CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  cost INTEGER NOT NULL, price INTEGER NOT NULL, qty INTEGER NOT NULL DEFAULT 0,
  category_id INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS sales(
  id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  cost INTEGER NOT NULL, price INTEGER NOT NULL, seller_id INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS expenses(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, amount INTEGER NOT NULL, by_id INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""
MIGRATIONS = [
    "ALTER TABLE users ADD COLUMN perms TEXT",
    "ALTER TABLE products ADD COLUMN category_id INTEGER",
]
DEFAULT_CATEGORIES = ["Chehol", "Zaryadka", "Kabel", "Naushnik", "Boshqa"]


def prepare_path():
    """Papkani yaratadi. Yozib bo'lmasa vaqtincha lokal faylga o'tadi."""
    global DB_PATH
    try:
        folder = os.path.dirname(DB_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(DB_PATH, "a"):
            pass
    except OSError as e:
        logging.warning("%s ochilmadi (%s). Vaqtincha shop.db. Railway'da Volume ulang!", DB_PATH, e)
        DB_PATH = "shop.db"


async def init_db():
    prepare_path()
    async with aiosqlite.connect(DB_PATH) as d:
        await d.executescript(SCHEMA)
        for sql in MIGRATIONS:
            try:
                await d.execute(sql)
            except sqlite3.OperationalError:
                pass
        for c in DEFAULT_CATEGORIES:
            await d.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)", (c,))
        await d.commit()


async def q_all(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        d.row_factory = aiosqlite.Row
        cur = await d.execute(sql, args)
        return await cur.fetchall()


async def q_one(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        d.row_factory = aiosqlite.Row
        cur = await d.execute(sql, args)
        return await cur.fetchone()


async def q_run(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        cur = await d.execute(sql, args)
        await d.commit()
        return cur.rowcount, cur.lastrowid


async def gs(key):
    r = await q_one("SELECT value FROM settings WHERE key=?", (key,))
    if r is None:
        return SET[key][1] if key in SET else None
    try:
        return int(r["value"])
    except (TypeError, ValueError):
        return r["value"]


async def set_setting(key, value):
    await q_run("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


# ---- foydalanuvchilar ----
async def get_user(uid):
    return await q_one("SELECT * FROM users WHERE tg_id=?", (uid,))


async def save_user(uid, name, role, perms):
    await q_run("INSERT OR REPLACE INTO users(tg_id,name,role,perms) VALUES(?,?,?,?)",
                (uid, name, role, ",".join(sorted(perms))))


def resolve_perms(u) -> set:
    if u["role"] == "owner":
        return set(OWNER_PERMS)
    if u["perms"] is not None:
        return {x for x in u["perms"].split(",") if x}
    return set(DEFAULT_PERMS.get(u["role"], ["sell"]))


async def perms_by_id(uid) -> set:
    if uid in OWNER_IDS:
        return set(OWNER_PERMS)
    u = await get_user(uid)
    return resolve_perms(u) if u else set()


async def perms_of(tg_user) -> set:
    """Super adminni avtomatik ro'yxatga oladi."""
    if tg_user.id in OWNER_IDS:
        u = await get_user(tg_user.id)
        if not u or u["role"] != "owner":
            await save_user(tg_user.id, tg_user.full_name, "owner", OWNER_PERMS)
        return set(OWNER_PERMS)
    return await perms_by_id(tg_user.id)


async def staff_ids(perm):
    ids = set(OWNER_IDS)
    for u in await q_all("SELECT * FROM users"):
        if perm in resolve_perms(u):
            ids.add(u["tg_id"])
    return ids


async def user_name(uid):
    u = await get_user(uid)
    return u["name"] if u else str(uid)


async def create_code(role):
    code = secrets.token_hex(3).upper()
    await q_run("INSERT INTO codes(code,role) VALUES(?,?)", (code, role))
    return code


async def use_code(code, uid):
    row = await q_one("SELECT * FROM codes WHERE code=? AND used_by IS NULL", (code.strip().upper(),))
    if not row:
        return None
    await q_run("UPDATE codes SET used_by=? WHERE code=?", (uid, row["code"]))
    return row["role"]


# ---- tovarlar ----
async def categories():
    return await q_all("SELECT * FROM categories ORDER BY id")


async def add_category(name):
    await q_run("INSERT OR IGNORE INTO categories(name) VALUES(?)", (name.strip().capitalize(),))
    return (await q_one("SELECT id FROM categories WHERE name=?", (name.strip().capitalize(),)))["id"]


async def product_by_code(code):
    return await q_one("SELECT * FROM products WHERE code=?", ((code or "").strip().upper(),))


async def product_by_id(pid):
    return await q_one("SELECT * FROM products WHERE id=?", (pid,))


async def all_products():
    return await q_all("SELECT p.*, COALESCE(c.name,'Boshqa') AS cat FROM products p "
                       "LEFT JOIN categories c ON c.id=p.category_id ORDER BY cat, p.name")


async def search_products(text):
    words = re.findall(r"\w+", text.lower())[:5]
    if not words:
        return []
    sql = "SELECT * FROM products WHERE " + " AND ".join(["lower(name) LIKE ?"] * len(words)) + " LIMIT 15"
    return await q_all(sql, tuple(f"%{w}%" for w in words))


async def next_code():
    r = await q_one("SELECT COALESCE(MAX(id),0)+1 AS n FROM products")
    n = r["n"]
    while await product_by_code(str(n).zfill(3)):
        n += 1
    return str(n).zfill(3)


async def add_product(code, name, cost, price, qty, cat_id):
    try:
        await q_run("INSERT INTO products(code,name,cost,price,qty,category_id,created_at) VALUES(?,?,?,?,?,?,?)",
                    (code.upper(), name.strip(), cost, price, qty, cat_id, ts()))
        return True
    except sqlite3.IntegrityError:
        return False


async def restock(pid, add_qty, cost, price):
    await q_run("UPDATE products SET qty=qty+?, cost=COALESCE(?,cost), price=COALESCE(?,price) WHERE id=?",
                (add_qty, cost, price, pid))


async def delete_product(code):
    n, _ = await q_run("DELETE FROM products WHERE code=?", (code.strip().upper(),))
    return n


# ---- sotuv va statistika ----
async def record_sale(pid, qty, price, seller_id):
    async with aiosqlite.connect(DB_PATH) as d:
        cur = await d.execute("UPDATE products SET qty=qty-? WHERE id=? AND qty>=?", (qty, pid, qty))
        if cur.rowcount == 0:
            return False
        await d.execute("INSERT INTO sales(product_id,qty,cost,price,seller_id,created_at) "
                        "SELECT id,?,cost,?,?,? FROM products WHERE id=?", (qty, price, seller_id, ts(), pid))
        await d.commit()
        return True


async def sold_days(pid, days):
    r = await q_one("SELECT COALESCE(SUM(qty),0) AS n FROM sales WHERE product_id=? AND created_at>=?",
                    (pid, ts(now() - timedelta(days=days))))
    return r["n"]


def period(kind):
    n = now()
    d0 = n.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "day":
        return d0, d0 + timedelta(days=1), "Bugungi"
    if kind == "week":
        s = d0 - timedelta(days=d0.weekday())
        return s, s + timedelta(days=7), "Haftalik"
    if kind == "month":
        s = d0.replace(day=1)
        return s, (s + timedelta(days=32)).replace(day=1), "Oylik"
    if kind == "prevmonth":
        e = d0.replace(day=1)
        return (e - timedelta(days=1)).replace(day=1), e, "O'tgan oy"
    s = d0.replace(month=1, day=1)
    return s, s.replace(year=s.year + 1), "Yillik"


async def stats(s, e):
    a, b = ts(s), ts(e)
    r = await q_one("SELECT COALESCE(SUM(price*qty),0) AS rev, COALESCE(SUM(cost*qty),0) AS cost, "
                    "COALESCE(SUM(qty),0) AS units, COUNT(*) AS n FROM sales WHERE created_at>=? AND created_at<?", (a, b))
    x = await q_one("SELECT COALESCE(SUM(amount),0) AS s FROM expenses WHERE created_at>=? AND created_at<?", (a, b))
    return {"rev": r["rev"], "cost": r["cost"], "units": r["units"], "n": r["n"], "exp": x["s"]}


async def top_products(s, e, limit=5):
    return await q_all(
        "SELECT p.name AS name, SUM(s.qty) AS units, SUM((s.price-s.cost)*s.qty) AS profit FROM sales s "
        "LEFT JOIN products p ON p.id=s.product_id WHERE s.created_at>=? AND s.created_at<? "
        "GROUP BY s.product_id ORDER BY units DESC LIMIT ?", (ts(s), ts(e), limit))


async def slow_products(days=30, limit=8):
    return await q_all(
        "SELECT p.name AS name, p.qty AS qty FROM products p WHERE p.qty>0 AND NOT EXISTS "
        "(SELECT 1 FROM sales s WHERE s.product_id=p.id AND s.created_at>=?) "
        "ORDER BY p.qty*p.cost DESC LIMIT ?", (ts(now() - timedelta(days=days)), limit))


async def low_stock_list(limit=15):
    return await q_all("SELECT name, qty FROM products WHERE qty<=? ORDER BY qty LIMIT ?",
                       (await gs("low_stock"), limit))


async def category_sales(s, e):
    return await q_all(
        "SELECT COALESCE(c.name,'Boshqa') AS cat, SUM(s.qty) AS units, SUM(s.price*s.qty) AS rev FROM sales s "
        "LEFT JOIN products p ON p.id=s.product_id LEFT JOIN categories c ON c.id=p.category_id "
        "WHERE s.created_at>=? AND s.created_at<? GROUP BY cat ORDER BY rev DESC", (ts(s), ts(e)))


async def seller_totals(s, e):
    return await q_all("SELECT seller_id, SUM(price*qty) AS total FROM sales WHERE created_at>=? AND created_at<? "
                       "GROUP BY seller_id ORDER BY total DESC", (ts(s), ts(e)))


async def seller_total(uid, s, e):
    r = await q_one("SELECT COALESCE(SUM(price*qty),0) AS t FROM sales WHERE seller_id=? AND created_at>=? "
                    "AND created_at<?", (uid, ts(s), ts(e)))
    return r["t"]


async def bonus_in(uid, s, e):
    """(savdo, bonus, bonus olingan kunlar). Kunlik savdo chegaradan oshsa, shu kun savdosidan foiz."""
    target, pct = await gs("bonus_target"), await gs("bonus_pct")
    rows = await q_all("SELECT substr(created_at,1,10) AS d, SUM(price*qty) AS t FROM sales WHERE seller_id=? "
                       "AND created_at>=? AND created_at<? GROUP BY d", (uid, ts(s), ts(e)))
    total = sum(r["t"] for r in rows)
    hit = [r["t"] for r in rows if r["t"] >= target]
    return total, sum(t * pct // 100 for t in hit), len(hit)


# ============================ AI (Groq + Gemini) ============================
ai_last_error = ""


class AIError(Exception):
    pass


async def _post(url, headers, body):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as s:
        async with s.post(url, headers=headers, json=body) as r:
            txt = await r.text()
            if r.status >= 400:
                raise AIError(f"HTTP {r.status}: {txt[:200]}")
            return json.loads(txt)


async def call_groq(system, user, as_json):
    last = None
    for model in dict.fromkeys([GROQ_MODEL, "llama-3.3-70b-versatile", "llama-3.1-8b-instant"]):
        body = {"model": model, "temperature": 0.2,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if as_json:
            body["response_format"] = {"type": "json_object"}
        try:
            data = await _post("https://api.groq.com/openai/v1/chat/completions",
                               {"Authorization": f"Bearer {GROQ_API_KEY}"}, body)
            return data["choices"][0]["message"]["content"]
        except AIError as e:
            last = e
            if "HTTP 400" in str(e) or "HTTP 404" in str(e):
                continue
            raise
    raise last


async def call_gemini(system, user, as_json):
    last = None
    for model in dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"]):
        gen = {"temperature": 0.2}
        if as_json:
            gen["responseMimeType"] = "application/json"
        body = {"system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": gen}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        try:
            data = await _post(url, {}, body)
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        except AIError as e:
            last = e
            if "HTTP 404" in str(e) or "HTTP 400" in str(e):
                continue
            raise
    raise last


def providers():
    out = []
    if GROQ_API_KEY:
        out.append(("Groq", call_groq))
    if GEMINI_API_KEY:
        out.append(("Gemini", call_gemini))
    return out


async def ai_ready() -> bool:
    return bool(providers()) and bool(await gs("ai_on"))


def parse_json(raw):
    raw = (raw or "").strip()
    a, b = raw.find("{"), raw.rfind("}")
    if a < 0 or b < 0:
        return None
    try:
        data = json.loads(raw[a:b + 1])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


async def ai_json(system, user, validate=None):
    """Avval Groq, bo'lmasa Gemini. Javob tekshiruvdan o'tmasa keyingisi urinadi."""
    global ai_last_error
    errors = []
    for name, fn in providers():
        try:
            data = parse_json(await fn(system, user, True))
            if data is not None and (validate is None or validate(data)):
                return data
            errors.append(f"{name}: javob mos kelmadi")
        except Exception as e:
            errors.append(f"{name}: {e}")
    ai_last_error = "; ".join(errors)
    logging.warning("AI xato: %s", ai_last_error)
    return None


async def ai_text(system, user):
    global ai_last_error
    errors = []
    for name, fn in providers():
        try:
            txt = (await fn(system, user, False)).strip()
            if txt:
                return txt
        except Exception as e:
            errors.append(f"{name}: {e}")
    ai_last_error = "; ".join(errors) or "javob bo'sh"
    logging.warning("AI xato: %s", ai_last_error)
    return None


PARSE_SYSTEM = """Sen aksesuar do'koni (chehol, zaryadchik, kabel va h.k.) botining yordamchisisan.
Sotuvchi oddiy o'zbekcha yozadi, imlo xatolari bo'lishi mumkin. Quyidagi tovarlar ro'yxatidan
(KOD | nom | narx) eng mos tovarni top. Faqat JSON qaytar:
{"intent": "sale" | "search" | "ask" | "other",
 "code": "tovar kodi yoki null",
 "qty": son (aytilmasa 1),
 "price": bitta dona uchun so'mdagi to'liq narx yoki null}
Qoidalar:
- Sotmoqchi yoki narx so'rayotgan bo'lsa intent="sale". Faqat tovar haqida so'rasa "search".
- Do'kon haqida savol, tahlil, maslahat, hisobot so'ralsa intent="ask".
- "30 min", "30 ming", "30k", "30 ga" = 30000. "35 minliki" tovarning ro'yxat narxi, so'ralgan narx emas.
  "30 qilib ber", "30 ga ber" => price=30000. Narx aytilmasa price=null.
- Ro'yxatda mos tovar bo'lmasa code=null. Kodni ro'yxatdan aynan ko'chir."""

ADVISOR_SYSTEM = """Sen aksesuar do'konining aqlli maslahatchisisan. Faqat o'zbek tilida (lotin) yoz.
Faqat berilgan ma'lumotdan foydalan, raqamlarni o'zing to'qima. Amaliy va qisqa bo'l:
nima yaxshi ketyapti, nima sekin (chegirma kerakmi), nimani buyurtma qilish kerak, qaysi yangi
tovar turini qo'shish mumkin, xarajat yoki zarar bo'lsa ogohlantir. Eng ko'pi 8 ta qisqa band, emoji ishlat."""


async def store_context() -> str:
    n = now()
    t0, t1, _ = period("day")
    today = await stats(t0, t1)
    mo = await stats(n - timedelta(days=30), n + timedelta(days=1))
    fast = await top_products(n - timedelta(days=30), n + timedelta(days=1), 8)
    slow = await slow_products(30, 8)
    low = await low_stock_list(8)
    cats = await category_sales(n - timedelta(days=30), n + timedelta(days=1))
    L = [f"BUGUN: savdo {money(today['rev'])}, yalpi foyda {money(today['rev'] - today['cost'])}, "
         f"xarajat {money(today['exp'])}, {today['units']} dona",
         f"OXIRGI 30 KUN: savdo {money(mo['rev'])}, yalpi foyda {money(mo['rev'] - mo['cost'])}, "
         f"xarajat {money(mo['exp'])}, {mo['units']} dona"]
    if fast:
        L.append("TEZ KETAYOTGAN: " + "; ".join(f"{r['name']} ({r['units']} dona, foyda {money(r['profit'])})" for r in fast))
    if slow:
        L.append("30 KUNDA SOTILMAGAN: " + "; ".join(f"{r['name']} ({r['qty']} ta)" for r in slow))
    if low:
        L.append("QOLDIQ KAM: " + "; ".join(f"{r['name']} ({r['qty']} ta)" for r in low))
    if cats:
        L.append("TURLAR BO'YICHA (30 kun): " + "; ".join(f"{r['cat']}: {r['units']} dona, {money(r['rev'])}" for r in cats))
    return "\n".join(L)


async def ai_advice(question=None):
    ctx = await store_context()
    q = question or "Umumiy tahlil qil va tavsiyalar ber."
    return await ai_text(ADVISOR_SYSTEM, f"MA'LUMOT:\n{ctx}\n\nSAVOL: {q}")


# ---- AI ishlamasa: oddiy (offline) tushunish ----
STOP = {"ber", "beray", "bering", "berolamizmi", "berasizmi", "qilib", "qil", "ga", "ta", "dona", "min", "ming", "k",
        "minlik", "minliki", "minlikni", "sot", "sotay", "sotaman", "narx", "narxi", "narxda", "so'm", "som",
        "bolsa", "bo'lsa", "boladimi", "bo'ladimi", "sal", "ol", "oldi", "uchun", "va", "bilan"}


def offline_parse(text, products):
    low = text.lower().replace("'", "").replace("’", "")
    words = [w for w in re.findall(r"[^\W\d_]+", low) if w not in STOP and len(w) > 1]
    nums = []
    qty = 1
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(ming|min|k|ta|dona)?", low):
        v = float(m.group(1).replace(",", "."))
        suf = m.group(2)
        if suf in ("ta", "dona"):
            qty = max(1, int(v))
        else:
            nums.append(fix_money(v * (1000 if suf in ("ming", "min", "k") else 1)))
    if not words or not products:
        return None
    best, best_score = None, 0.0
    for p in products:
        pw = re.findall(r"[^\W\d_]+", p["name"].lower().replace("'", ""))
        if not pw:
            continue
        hits = [max(difflib.SequenceMatcher(None, w, x).ratio() for x in pw) for w in words]
        good = [h for h in hits if h >= 0.72]
        if not good:
            continue
        score = sum(good) / len(words)
        if score > best_score:
            best, best_score = p, score
    if not best or best_score < 0.55:
        return None
    price = None
    if nums:
        price = nums[-1]
        if len(nums) == 1 and nums[0] == best["price"]:
            price = None
    if not nums and qty == 1 and not re.search(r"\b(ber|sot|ol)\w*", low):
        return {"intent": "search", "code": best["code"]}
    return {"intent": "sale", "code": best["code"], "qty": qty, "price": price}


# ============================ HISOBOTLAR ============================
async def build_report(kind) -> str:
    s, e, label = period(kind)
    st = await stats(s, e)
    gross = st["rev"] - st["cost"]
    salary = int(await gs("seller_salary") * SAL_MULT[kind])
    net = gross - st["exp"] - salary
    pp = await gs("partner_pct")
    partner = net * pp // 100
    owner = net - partner
    pid = await gs("partner_id")
    pname = await user_name(int(pid)) if pid else "Hamkor"
    span = s.strftime("%d.%m.%Y") if kind == "day" else f"{s:%d.%m.%Y} - {(e - timedelta(days=1)):%d.%m.%Y}"
    L = [f"📊 {label} hisobot ({span})", "",
         f"💰 Savdo: {money(st['rev'])}",
         f"📦 Sotilgan: {st['units']} dona ({st['n']} ta sotuv)",
         f"🧾 Kelish narxi: {money(st['cost'])}",
         f"📈 Yalpi foyda: {money(gross)}",
         f"💸 Xarajat: {money(st['exp'])}"]
    if salary:
        L.append(f"👷 Sotuvchi oyligi: {money(salary)}")
    L.append(f"{'✅ Sof foyda' if net >= 0 else '🔻 ZARAR'}: {money(net)}")
    L.append(f"🤝 Bo'linishi: sizga {money(owner)} | {pname} {money(partner)} ({pp}%)")
    if net < 0:
        L += ["", "⚠️ Diqqat: bu davrda zarar bor! Xarajatlarni va past narxdagi sotuvlarni tekshiring."]
    top = await top_products(s, e, 5)
    if top:
        L += ["", "🔥 Eng ko'p sotilgan:"] + [f"  {i}. {r['name']}: {r['units']} dona (foyda {money(r['profit'])})"
                                              for i, r in enumerate(top, 1)]
    if kind in ("week", "month", "prevmonth", "year"):
        slow = await slow_products(30, 5)
        if slow:
            L += ["", "🐢 30 kunda sotilmagan:"] + [f"  • {r['name']} ({r['qty']} ta)" for r in slow]
    low = await low_stock_list(8)
    if low:
        L += ["", "⚠️ Qoldiq kam:"] + [f"  • {r['name']}: {r['qty']} ta" for r in low]
    if kind in ("day", "month", "prevmonth"):
        sellers = await seller_totals(s, e)
        if sellers:
            target = await gs("bonus_target")
            L += ["", "🏆 Sotuvchilar:"]
            for r in sellers:
                nm = await user_name(r["seller_id"]) if r["seller_id"] else "?"
                if kind == "day":
                    reached = r["total"] >= target
                    bonus = r["total"] * await gs("bonus_pct") // 100 if reached else 0
                    L.append(f"  • {nm}: {money(r['total'])}" + (f" 🎉 bonus {money(bonus)}" if reached else
                                                                 f" (bonusgacha {money(target - r['total'])})"))
                else:
                    tot, bonus, days = await bonus_in(r["seller_id"], s, e)
                    L.append(f"  • {nm}: {money(tot)}, bonus {money(bonus)} ({days} kun)")
    return "\n".join(L)


async def my_sales_text(uid) -> str:
    t0, t1, _ = period("day")
    m0, m1, _ = period("month")
    target, pct = await gs("bonus_target"), await gs("bonus_pct")
    today = await seller_total(uid, t0, t1)
    tot, bonus, days = await bonus_in(uid, m0, m1)
    L = [f"💰 Bugungi savdo: {money(today)}"]
    if today >= target:
        L.append(f"🎉 Bonus ochildi! Bugungi bonus: {money(today * pct // 100)} ({pct}%)")
    else:
        L.append(f"🎯 Bonusgacha: {money(target - today)} qoldi (chegara {money(target)})")
    L += ["", f"📅 Shu oy savdosi: {money(tot)}", f"🏆 Shu oy bonusi: {money(bonus)} ({days} kun)"]
    return "\n".join(L)


async def products_text(show_cost: bool) -> str:
    items = await all_products()
    if not items:
        return "Hozircha tovar yo'q."
    low = await gs("low_stock")
    L, cat = [], None
    for p in items:
        if p["cat"] != cat:
            cat = p["cat"]
            L.append(f"\n📁 {cat}")
        line = f"{p['code']} | {p['name']} | {money(p['price'])} | {p['qty']} ta"
        if p["qty"] <= low:
            line += " ⚠️"
        if show_cost:
            line += f" | kelish {money(p['cost'])}"
        L.append(line)
    return "\n".join(L).strip()


def product_card(p, show_cost):
    s = f"🏷 {p['name']}\nKod: {p['code']}\nNarxi: {money(p['price'])}\nQoldiq: {p['qty']} ta"
    if show_cost:
        s += f"\nKelish narxi: {money(p['cost'])}\nFoyda (1 dona): {money(p['price'] - p['cost'])}"
    return s


# ============================ BOT ============================
dp = Dispatcher(storage=MemoryStorage())


class Login(StatesGroup):
    code = State()


class AddP(StatesGroup):
    newcat = State()
    name = State()
    code = State()
    cost = State()
    price = State()
    qty = State()


class Rest(StatesGroup):
    find = State()
    qty = State()
    cost = State()
    price = State()


class Exp(StatesGroup):
    text = State()


class SetVal(StatesGroup):
    value = State()


class Imp(StatesGroup):
    file = State()


async def send_long(m: Message, text: str, **kw):
    for i in range(0, len(text), 3800):
        await m.answer(text[i:i + 3800], **kw)


async def notify(bot: Bot, ids, text, exclude=None):
    for uid in ids:
        if uid == exclude:
            continue
        try:
            await bot.send_message(uid, text)
        except Exception as e:
            logging.info("xabar yuborilmadi %s: %s", uid, e)


async def menu_for(uid):
    p = await perms_by_id(uid)
    b = ReplyKeyboardBuilder()
    b.button(text=BTN_PRODUCTS)
    if "sell" in p:
        b.button(text=BTN_MY)
    if "add" in p:
        b.button(text=BTN_ADD)
        b.button(text=BTN_RESTOCK)
    if "expense" in p:
        b.button(text=BTN_EXPENSE)
    if "reports" in p:
        b.button(text=BTN_REPORTS)
    if "ai" in p:
        b.button(text=BTN_AI)
    if "manage" in p:
        b.button(text=BTN_USERS)
        b.button(text=BTN_SETTINGS)
        b.button(text=BTN_DB)
    b.adjust(2)
    return b.as_markup(resize_keyboard=True)


async def need(m: Message, perm: str) -> bool:
    if perm in await perms_of(m.from_user):
        return True
    await m.answer("⛔ Sizda bu amal uchun ruxsat yo'q.")
    return False


async def ai_failed_text():
    return f"⚠️ AI hozir javob bermadi.\nSabab: {ai_last_error[:300]}\n/ai_test buyrug'i bilan tekshiring."


# ---------- /start, login ----------
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    perms = await perms_of(m.from_user)
    if not perms:
        await m.answer("🔐 Kirish kodini yuboring:")
        await state.set_state(Login.code)
        return
    u = await get_user(m.from_user.id)
    await m.answer(f"Xush kelibsiz, {m.from_user.first_name}! ({ROLE_NAMES.get(u['role'], u['role'])})",
                   reply_markup=await menu_for(m.from_user.id))
    if "reports" in perms:
        await m.answer(await build_report("day"))
    elif "sell" in perms:
        await m.answer(await my_sales_text(m.from_user.id))
    if "reports" in perms:
        low = await low_stock_list(10)
        if low:
            await m.answer("⚠️ Qoldiq kam:\n" + "\n".join(f"• {r['name']}: {r['qty']} ta" for r in low))
    if "ai" in perms and await ai_ready():
        await bot.send_chat_action(m.chat.id, "typing")
        adv = await ai_advice()
        await m.answer("🤖 AI maslahati:\n\n" + adv if adv else await ai_failed_text())
    elif "manage" in perms and not providers():
        await m.answer("ℹ️ AI hali ulanmagan. Railway Variables'ga GROQ_API_KEY va/yoki GEMINI_API_KEY qo'shing.")


@dp.message(Login.code)
async def login(m: Message, state: FSMContext, bot: Bot):
    role = await use_code(m.text or "", m.from_user.id)
    if not role:
        await m.answer("❌ Kod noto'g'ri yoki ishlatilgan. Qayta urinib ko'ring:")
        return
    await save_user(m.from_user.id, m.from_user.full_name, role, DEFAULT_PERMS.get(role, ["sell"]))
    await state.clear()
    await m.answer(f"✅ Kirdingiz! Rolingiz: {ROLE_NAMES.get(role, role)}",
                   reply_markup=await menu_for(m.from_user.id))
    await notify(bot, OWNER_IDS, f"🆕 {m.from_user.full_name} {ROLE_NAMES.get(role, role)} sifatida qo'shildi.")


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=await menu_for(m.from_user.id))


@dp.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer("Tovar nomi yoki kodini yozing. Sotish uchun oddiy gap bilan yozing, masalan:\n"
                   "apl chehol prazrachnik 30 ga ber\n\n/start - bosh sahifa\n/cancel - bekor qilish\n"
                   "/ai_test - AI ni tekshirish (super admin)")


@dp.message(Command("ai_test"))
async def ai_test(m: Message):
    if "manage" not in await perms_of(m.from_user):
        return
    L = [f"AI yoqilgan (sozlama): {'ha' if await gs('ai_on') else 'YOQ'}"]
    if not providers():
        L.append("❌ Hech qanday kalit yo'q. Railway Variables'ga GROQ_API_KEY yoki GEMINI_API_KEY qo'shing.")
    for name, fn in providers():
        try:
            r = await fn("Qisqa javob ber.", "Salom deb yoz", False)
            L.append(f"✅ {name} ishlayapti: {r.strip()[:40]}")
        except Exception as e:
            L.append(f"❌ {name}: {e}")
    await m.answer("\n".join(L))


@dp.message(Command("del"))
async def del_cmd(m: Message):
    if "manage" not in await perms_of(m.from_user):
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Foydalanish: /del KOD")
        return
    await m.answer("🗑 O'chirildi." if await delete_product(parts[1]) else "Bunday kod topilmadi.")


# ---------- menyu tugmalari (holatni tozalab, shu zahoti ishlaydi) ----------
@dp.message(F.text == BTN_PRODUCTS)
async def btn_products(m: Message, state: FSMContext):
    await state.clear()
    perms = await perms_of(m.from_user)
    if perms:
        await send_long(m, await products_text("cost" in perms))


@dp.message(F.text == BTN_MY)
async def btn_my(m: Message, state: FSMContext):
    await state.clear()
    if await need(m, "sell"):
        await m.answer(await my_sales_text(m.from_user.id))


@dp.message(F.text == BTN_REPORTS)
async def btn_reports(m: Message, state: FSMContext):
    await state.clear()
    if not await need(m, "reports"):
        return
    b = InlineKeyboardBuilder()
    for k, t in (("day", "📊 Kunlik"), ("week", "📅 Haftalik"), ("month", "🗓 Oylik"), ("year", "📆 Yillik"),
                 ("fast", "🔥 Tez ketayotgan"), ("slow", "🐢 Sekin ketayotgan"), ("stock", "📦 Qoldiq"),
                 ("bonus", "🏆 Bonus")):
        b.button(text=t, callback_data=f"rep:{k}")
    b.adjust(2)
    await m.answer("Qaysi hisobot?", reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("rep:"))
async def cb_report(c: CallbackQuery):
    if "reports" not in await perms_by_id(c.from_user.id):
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    k = c.data.split(":")[1]
    n = now()
    if k in ("day", "week", "month", "year"):
        text = await build_report(k)
    elif k == "fast":
        rows = await top_products(n - timedelta(days=30), n + timedelta(days=1), 10)
        text = "🔥 Oxirgi 30 kunda eng tez ketganlar:\n" + ("\n".join(
            f"{i}. {r['name']}: {r['units']} dona (foyda {money(r['profit'])})" for i, r in enumerate(rows, 1))
            or "Hali sotuv yo'q.")
    elif k == "slow":
        rows = await slow_products(30, 10)
        text = "🐢 30 kunda sotilmaganlar (chegirma qilib ko'ring):\n" + ("\n".join(
            f"• {r['name']}: {r['qty']} ta" for r in rows) or "Hammasi sotilyapti 👍")
    elif k == "stock":
        rows = await low_stock_list(30)
        v = await q_one("SELECT COALESCE(SUM(cost*qty),0) AS v FROM products")
        text = "📦 Qoldig'i kam tovarlar:\n" + ("\n".join(f"• {r['name']}: {r['qty']} ta" for r in rows)
                                              or "Hammasida yetarli.") + f"\n\nOmbordagi tovar qiymati (kelish narxida): {money(v['v'])}"
    else:
        s, e, _ = period("month")
        sellers = await seller_totals(s, e)
        L = [f"🏆 Shu oy bonuslar (kunlik savdo {money(await gs('bonus_target'))} dan oshsa, {await gs('bonus_pct')}%):"]
        for r in sellers:
            tot, bonus, days = await bonus_in(r["seller_id"], s, e)
            L.append(f"• {await user_name(r['seller_id'])}: savdo {money(tot)}, bonus {money(bonus)} ({days} kun)")
        text = "\n".join(L) if sellers else "Hali sotuv yo'q."
    await c.message.answer(text)
    await c.answer()


@dp.message(F.text == BTN_AI)
async def btn_ai(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    if not await need(m, "ai"):
        return
    if not await ai_ready():
        await m.answer("AI o'chirilgan yoki kalit yo'q. /ai_test bilan tekshiring.")
        return
    await bot.send_chat_action(m.chat.id, "typing")
    adv = await ai_advice()
    await m.answer(("🤖 AI tahlili:\n\n" + adv + "\n\nIstalgan savolni shunchaki yozing, AI javob beradi.")
                   if adv else await ai_failed_text())


# ---------- foydalanuvchilar (super admin) ----------
def users_markup(rows):
    b = InlineKeyboardBuilder()
    for u in rows:
        b.button(text=f"👤 {u['name']} ({ROLE_NAMES.get(u['role'], u['role'])})", callback_data=f"u:{u['tg_id']}")
    b.button(text="🔑 Admin kodi", callback_data="newcode:admin")
    b.button(text="🔑 Sotuvchi kodi", callback_data="newcode:seller")
    b.adjust(1)
    return b.as_markup()


@dp.message(F.text == BTN_USERS)
async def btn_users(m: Message, state: FSMContext):
    await state.clear()
    if await need(m, "manage"):
        await m.answer("Foydalanuvchilar. Birini bosib ruxsatlarini o'zgartiring:",
                       reply_markup=users_markup(await q_all("SELECT * FROM users ORDER BY role, name")))


@dp.callback_query(F.data.startswith("newcode:"))
async def cb_newcode(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    role = c.data.split(":")[1]
    code = await create_code(role)
    await c.message.answer(f"🔑 {ROLE_NAMES[role]} uchun kod: <code>{code}</code>\nBir marta ishlaydi. "
                           "Botga /start bosib shu kodni yuborsin.", parse_mode="HTML")
    await c.answer()


async def user_card(uid):
    u = await get_user(uid)
    perms = resolve_perms(u)
    b = InlineKeyboardBuilder()
    for k, label in PERMS.items():
        b.button(text=("✅ " if k in perms else "❌ ") + label, callback_data=f"tp:{uid}:{k}")
    b.button(text="🤝 Hamkor qilish", callback_data=f"partner:{uid}")
    b.button(text="🗑 Chiqarib yuborish", callback_data=f"ud:{uid}")
    b.adjust(1)
    return f"👤 {u['name']}\nRol: {ROLE_NAMES.get(u['role'], u['role'])}\nID: {uid}\n\nRuxsatlar:", b.as_markup()


@dp.callback_query(F.data.startswith("u:"))
async def cb_user(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    uid = int(c.data.split(":")[1])
    u = await get_user(uid)
    if not u:
        await c.answer("Topilmadi")
        return
    if u["role"] == "owner":
        await c.answer("Super adminni o'zgartirib bo'lmaydi", show_alert=True)
        return
    text, kb = await user_card(uid)
    await c.message.answer(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("tp:"))
async def cb_toggle(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    _, uid, perm = c.data.split(":")
    uid = int(uid)
    u = await get_user(uid)
    if not u or u["role"] == "owner":
        await c.answer()
        return
    perms = resolve_perms(u)
    perms.symmetric_difference_update({perm})
    await save_user(uid, u["name"], u["role"], perms)
    text, kb = await user_card(uid)
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await c.answer("Saqlandi")


@dp.callback_query(F.data.startswith("ud:"))
async def cb_user_del(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    uid = int(c.data.split(":")[1])
    if uid in OWNER_IDS:
        await c.answer("Super adminni o'chirib bo'lmaydi", show_alert=True)
        return
    await q_run("DELETE FROM users WHERE tg_id=?", (uid,))
    await c.message.answer("🗑 Foydalanuvchi chiqarib yuborildi.")
    await c.answer()


@dp.callback_query(F.data.startswith("partner:"))
async def cb_partner(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    uid = int(c.data.split(":")[1])
    await set_setting("partner_id", uid)
    await c.message.answer(f"🤝 Hamkor: {await user_name(uid)}. Foyda {await gs('partner_pct')}% ga bo'linadi.")
    await c.answer()


# ---------- sozlamalar (super admin) ----------
async def settings_markup():
    b = InlineKeyboardBuilder()
    for k, (label, _) in SET.items():
        b.button(text=f"{label}: {await gs(k)}", callback_data=f"set:{k}")
    pid = await gs("partner_id")
    b.button(text=f"🤝 Hamkor: {await user_name(int(pid)) if pid else 'tanlanmagan'}", callback_data="setpartner")
    b.adjust(1)
    return b.as_markup()


@dp.message(F.text == BTN_SETTINGS)
async def btn_settings(m: Message, state: FSMContext):
    await state.clear()
    if await need(m, "manage"):
        await m.answer("⚙️ Sozlamalar. O'zgartirmoqchi bo'lganingizni bosing:", reply_markup=await settings_markup())


@dp.callback_query(F.data == "setpartner")
async def cb_setpartner(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    rows = await q_all("SELECT * FROM users WHERE role!='owner' ORDER BY name")
    if not rows:
        await c.message.answer("Avval foydalanuvchi qo'shing (kod yaratib).")
    else:
        b = InlineKeyboardBuilder()
        for u in rows:
            b.button(text=u["name"], callback_data=f"partner:{u['tg_id']}")
        b.adjust(1)
        await c.message.answer("Kim hamkor bo'ladi?", reply_markup=b.as_markup())
    await c.answer()


@dp.callback_query(F.data.startswith("set:"))
async def cb_set(c: CallbackQuery, state: FSMContext):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    key = c.data.split(":")[1]
    await state.set_state(SetVal.value)
    await state.update_data(key=key)
    await c.message.answer(f"{SET[key][0]}\nHozir: {await gs(key)}\n\nYangi qiymatni yozing (bekor: /cancel):")
    await c.answer()


@dp.message(SetVal.value)
async def set_value(m: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    t = (m.text or "").lower().replace(" ", "")
    mult = 1
    for suf, mu in (("mln", 1_000_000), ("ming", 1000), ("min", 1000), ("k", 1000)):
        if t.endswith(suf):
            t, mult = t[: -len(suf)], mu
            break
    try:
        v = int(float(t) * mult)
    except ValueError:
        await m.answer("Raqam yozing:")
        return
    if (key.startswith("pct") or key in ("bonus_pct", "partner_pct")) and not 0 <= v <= 100:
        await m.answer("0 dan 100 gacha yozing:")
        return
    if key == "report_hour" and not 0 <= v <= 23:
        await m.answer("0 dan 23 gacha yozing:")
        return
    if key == "ai_on" and v not in (0, 1):
        await m.answer("1 (yoqish) yoki 0 (o'chirish) yozing:")
        return
    await set_setting(key, v)
    await state.clear()
    await m.answer("✅ Saqlandi.", reply_markup=await settings_markup())


# ---------- baza (super admin) ----------
@dp.message(F.text == BTN_DB)
async def btn_db(m: Message, state: FSMContext):
    await state.clear()
    if not await need(m, "manage"):
        return
    b = InlineKeyboardBuilder()
    b.button(text="⬇️ Bazani yuklab olish", callback_data="db:export")
    b.button(text="⬆️ Baza faylini qo'shish", callback_data="db:import")
    b.adjust(1)
    await m.answer("Ma'lumotlar bazasi:", reply_markup=b.as_markup())


@dp.callback_query(F.data == "db:export")
async def cb_export(c: CallbackQuery):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    await c.message.answer_document(FSInputFile(DB_PATH, filename="shop_backup.db"), caption="Baza nusxasi")
    await c.answer()


@dp.callback_query(F.data == "db:import")
async def cb_import(c: CallbackQuery, state: FSMContext):
    if "manage" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    await state.set_state(Imp.file)
    await c.message.answer("Baza faylini (.db) yuboring. Yangi tovarlar, sotuvlar va xarajatlar mavjud bazaga "
                           "QO'SHILADI (bor tovarlar qoldig'i o'zgarmaydi). Bekor: /cancel")
    await c.answer()


def merge_db_sync(main_path, other_path):
    con = sqlite3.connect(main_path)
    try:
        con.execute("ATTACH DATABASE ? AS o", (other_path,))
        tables = {r[0] for r in con.execute("SELECT name FROM o.sqlite_master WHERE type='table'")}
        if "products" not in tables:
            raise ValueError("bu bizning bot bazasi emas")
        cols = {r[1] for r in con.execute("PRAGMA o.table_info(products)")}
        if not {"code", "name", "cost", "price", "qty"} <= cols:
            raise ValueError("bu bizning bot bazasi emas")
        has_cat = "category_id" in cols and "categories" in tables
        if has_cat:
            con.execute("INSERT OR IGNORE INTO categories(name) SELECT name FROM o.categories")
        rows = con.execute("SELECT p.id,p.code,p.name,p.cost,p.price,p.qty," + ("c.name" if has_cat else "NULL") +
                           " FROM o.products p " + ("LEFT JOIN o.categories c ON c.id=p.category_id" if has_cat else "")
                           ).fetchall()
        idmap, new_p = {}, 0
        for oid, code, name, cost, price, qty, cname in rows:
            ex = con.execute("SELECT id FROM main.products WHERE code=?", (code,)).fetchone()
            if ex:
                idmap[oid] = ex[0]
                continue
            cid = None
            if cname:
                r = con.execute("SELECT id FROM main.categories WHERE name=?", (cname,)).fetchone()
                cid = r[0] if r else None
            cur = con.execute("INSERT INTO main.products(code,name,cost,price,qty,category_id,created_at) "
                              "VALUES(?,?,?,?,?,?,?)", (code, name, cost, price, qty, cid, ts()))
            idmap[oid] = cur.lastrowid
            new_p += 1
        new_s = new_e = 0
        if "sales" in tables:
            for pid, qty, cost, price, sid, at in con.execute(
                    "SELECT product_id,qty,cost,price,seller_id,created_at FROM o.sales").fetchall():
                npid = idmap.get(pid)
                if not npid or con.execute("SELECT 1 FROM main.sales WHERE product_id=? AND created_at=? AND price=? "
                                           "AND qty=?", (npid, at, price, qty)).fetchone():
                    continue
                con.execute("INSERT INTO main.sales(product_id,qty,cost,price,seller_id,created_at) VALUES(?,?,?,?,?,?)",
                            (npid, qty, cost, price, sid, at))
                new_s += 1
        if "expenses" in tables:
            for title, amount, by, at in con.execute("SELECT title,amount,by_id,created_at FROM o.expenses").fetchall():
                if con.execute("SELECT 1 FROM main.expenses WHERE title IS ? AND amount=? AND created_at=?",
                               (title, amount, at)).fetchone():
                    continue
                con.execute("INSERT INTO main.expenses(title,amount,by_id,created_at) VALUES(?,?,?,?)",
                            (title, amount, by, at))
                new_e += 1
        con.commit()
        return new_p, new_s, new_e
    finally:
        con.close()


@dp.message(Imp.file, F.document)
async def import_file(m: Message, state: FSMContext, bot: Bot):
    if "manage" not in await perms_of(m.from_user):
        return
    tmp = os.path.join(tempfile.gettempdir(), f"import_{m.from_user.id}.db")
    try:
        await bot.download(m.document, destination=tmp)
        p, s, e = await asyncio.to_thread(merge_db_sync, DB_PATH, tmp)
        await m.answer(f"✅ Qo'shildi: {p} ta yangi tovar, {s} ta sotuv, {e} ta xarajat.")
    except Exception as ex:
        await m.answer(f"❌ Qo'shib bo'lmadi: {ex}")
    finally:
        await state.clear()
        if os.path.exists(tmp):
            os.remove(tmp)


@dp.message(Imp.file)
async def import_wrong(m: Message):
    await m.answer("Iltimos, .db faylni hujjat sifatida yuboring (yoki /cancel).")


# ---------- tovar qo'shish ----------
@dp.message(F.text == BTN_ADD)
async def btn_add(m: Message, state: FSMContext):
    await state.clear()
    if not await need(m, "add"):
        return
    b = InlineKeyboardBuilder()
    for c in await categories():
        b.button(text=c["name"], callback_data=f"pc:{c['id']}")
    b.button(text="➕ Yangi tur", callback_data="pcnew")
    b.adjust(2)
    await m.answer("Tovar turini tanlang:", reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("pc:"))
async def cb_cat(c: CallbackQuery, state: FSMContext):
    if "add" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    await state.set_state(AddP.name)
    await state.update_data(cat=int(c.data.split(":")[1]))
    await c.message.answer("Tovar nomi? (masalan: Apple chehol prozrachnik)\nBekor: /cancel")
    await c.answer()


@dp.callback_query(F.data == "pcnew")
async def cb_catnew(c: CallbackQuery, state: FSMContext):
    if "add" not in await perms_by_id(c.from_user.id):
        await c.answer()
        return
    await state.set_state(AddP.newcat)
    await c.message.answer("Yangi tur nomini yozing (masalan: Planshet aksessuari):")
    await c.answer()


@dp.message(AddP.newcat)
async def add_newcat(m: Message, state: FSMContext):
    cid = await add_category(m.text or "Boshqa")
    await state.update_data(cat=cid)
    await state.set_state(AddP.name)
    await m.answer("✅ Tur qo'shildi. Tovar nomi?")


@dp.message(AddP.name)
async def add_name(m: Message, state: FSMContext):
    await state.update_data(name=(m.text or "").strip())
    await state.set_state(AddP.code)
    await m.answer("Tovar kodi? ('-' yozsangiz, o'zim kod beraman)")


@dp.message(AddP.code)
async def add_code(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    code = await next_code() if t == "-" else t.upper()
    if await product_by_code(code):
        await m.answer("Bu kod band. Boshqa kod yozing:")
        return
    await state.update_data(code=code)
    await state.set_state(AddP.cost)
    await m.answer(f"Kod: {code}\nKelish narxi? (masalan: 20000 yoki 20k)")


@dp.message(AddP.cost)
async def add_cost(m: Message, state: FSMContext):
    v, fixed = parse_amount(m.text)
    if not v:
        await m.answer("Raqam yozing, masalan 20000 yoki 20k:")
        return
    await state.update_data(cost=v)
    await state.set_state(AddP.price)
    await m.answer((f"({m.text} ni {money(v)} deb tushundim)\n" if fixed else "") + "Sotilish narxi?")


@dp.message(AddP.price)
async def add_price(m: Message, state: FSMContext):
    v, fixed = parse_amount(m.text)
    d = await state.get_data()
    if not v:
        await m.answer("Raqam yozing, masalan 35000 yoki 35k:")
        return
    if v < d["cost"]:
        await m.answer(f"Sotilish narxi kelish narxidan ({money(d['cost'])}) past, zarar bo'ladi. Qayta yozing:")
        return
    await state.update_data(price=v)
    await state.set_state(AddP.qty)
    await m.answer((f"({m.text} ni {money(v)} deb tushundim)\n" if fixed else "") + "Nechta kirim qilindi?")


@dp.message(AddP.qty)
async def add_qty(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        await m.answer("Butun son yozing:")
        return
    d = await state.get_data()
    ok = await add_product(d["code"], d["name"], d["cost"], d["price"], int(m.text), d["cat"])
    await state.clear()
    if ok:
        await m.answer("✅ Qo'shildi:\n\n" + product_card(await product_by_code(d["code"]), True))
    else:
        await m.answer("❌ Xatolik: kod band.")


# ---------- kirim (mavjud tovarga qo'shish) ----------
@dp.message(F.text == BTN_RESTOCK)
async def btn_restock(m: Message, state: FSMContext):
    await state.clear()
    if await need(m, "add"):
        await state.set_state(Rest.find)
        await m.answer("Qaysi tovar? Kod yoki nomini yozing:")


@dp.message(Rest.find)
async def rest_find(m: Message, state: FSMContext):
    p = await product_by_code(m.text)
    if not p:
        found = await search_products(m.text or "")
        if len(found) == 1:
            p = found[0]
        elif found:
            await m.answer("Bir nechta topildi, kodini yuboring:\n" + "\n".join(f"{r['code']} | {r['name']}" for r in found))
            return
        else:
            await m.answer("Topilmadi. Qayta yozing (yoki /cancel):")
            return
    await state.update_data(pid=p["id"])
    await state.set_state(Rest.qty)
    await m.answer(f"{p['name']}: hozir {p['qty']} ta.\nNechta kirim qilindi? (faqat narx o'zgarsa 0)")


@dp.message(Rest.qty)
async def rest_qty(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        await m.answer("Butun son yozing:")
        return
    await state.update_data(add=int(m.text))
    await state.set_state(Rest.cost)
    await m.answer("Yangi kelish narxi? (o'zgarmasa '-' yozing)")


@dp.message(Rest.cost)
async def rest_cost(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    v = None
    if t != "-":
        v, _ = parse_amount(t)
        if not v:
            await m.answer("Raqam yozing yoki '-' :")
            return
    await state.update_data(cost=v)
    await state.set_state(Rest.price)
    await m.answer("Yangi sotilish narxi? (o'zgarmasa '-' yozing)")


@dp.message(Rest.price)
async def rest_price(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    v = None
    if t != "-":
        v, _ = parse_amount(t)
        if not v:
            await m.answer("Raqam yozing yoki '-' :")
            return
    d = await state.get_data()
    p = await product_by_id(d["pid"])
    if (v or p["price"]) < (d["cost"] or p["cost"]):
        await m.answer("Sotilish narxi kelish narxidan past bo'lib qoladi. Qayta yozing:")
        return
    await restock(d["pid"], d["add"], d["cost"], v)
    await state.clear()
    await m.answer("✅ Yangilandi:\n\n" + product_card(await product_by_id(d["pid"]), True))


# ---------- xarajat ----------
@dp.message(F.text == BTN_EXPENSE)
async def btn_expense(m: Message, state: FSMContext):
    await state.clear()
    if await need(m, "expense"):
        await state.set_state(Exp.text)
        await m.answer("Xarajat nomi va summasini yozing. Masalan: ijara 500000")


@dp.message(Exp.text)
async def exp_text(m: Message, state: FSMContext, bot: Bot):
    text = re.sub(r"(?<=\d)\s+(?=\d{3}\b)", "", m.text or "")
    toks = text.split()
    idx = next((i for i in range(len(toks) - 1, -1, -1) if re.fullmatch(r"\d[\d.,]*(mln|ming|min|k)?", toks[i].lower())), None)
    if idx is None:
        await m.answer("Summani ham yozing. Masalan: ijara 500000")
        return
    amount, _ = parse_amount(toks[idx])
    title = " ".join(toks[:idx] + toks[idx + 1:]) or "Xarajat"
    await q_run("INSERT INTO expenses(title,amount,by_id,created_at) VALUES(?,?,?,?)",
                (title, amount, m.from_user.id, ts()))
    await state.clear()
    await m.answer(f"✅ Xarajat yozildi: {title} - {money(amount)}")
    s, e, _ = period("day")
    st = await stats(s, e)
    net = st["rev"] - st["cost"] - st["exp"]
    if net < 0:
        await notify(bot, await staff_ids("recv"), f"⚠️ Bugun zarar bo'lib qoldi: {money(net)}\n"
                     f"(savdo foydasi {money(st['rev'] - st['cost'])}, xarajat {money(st['exp'])})")


# ---------- sotuv: AI bilan ----------
async def floor_price(p, sold30):
    if sold30 >= await gs("fast_n"):
        pct = await gs("pct_fast")
    elif sold30 == 0:
        pct = await gs("pct_slow")
    else:
        pct = await gs("pct_mid")
    return math.ceil(p["cost"] * (1 + pct / 100) / 500) * 500


async def propose(m: Message, perms, p, qty, price):
    price = fix_money(price) if price else p["price"]
    if p["qty"] < qty:
        await m.answer(f"❌ Omborda {p['qty']} ta qolgan, {qty} ta yetmaydi.")
        return
    if price < p["cost"]:
        await m.answer("❌ Bu narxda zarar bo'ladi. Bunday narxda sotib bo'lmaydi.")
        return
    sold30 = await sold_days(p["id"], 30)
    floor = await floor_price(p, sold30)
    ok = price >= floor
    L = [f"🏷 {p['name']} ({p['code']})", f"Soni: {qty} ta", f"Narx: {money(price)} (1 dona)"]
    if price != p["price"]:
        L.append(f"Ro'yxat narxi: {money(p['price'])}")
    if sold30 >= await gs("fast_n"):
        L.append(f"🔥 Tez ketyapti (30 kunda {sold30} ta)")
    elif sold30 == 0:
        L.append("🐢 Oxirgi 30 kunda sotilmagan")
    if "cost" in perms:
        L += [f"Kelish narxi: {money(p['cost'])}", f"Foyda: {money((price - p['cost']) * qty)}"]
    L.append("")
    L.append("✅ Bu narxda berish mumkin." if ok else f"⚠️ Narx past. Tavsiya etilgan eng past narx: {money(floor)}")
    b = InlineKeyboardBuilder()
    b.button(text="✅ Sotish" if ok else "⚠️ Baribir sotish", callback_data=f"sell:{p['id']}:{qty}:{price}")
    b.button(text="❌ Bekor", callback_data="sellno")
    b.adjust(2)
    await m.answer("\n".join(L), reply_markup=b.as_markup())


@dp.callback_query(F.data == "sellno")
async def sell_no(c: CallbackQuery):
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Bekor qilindi")


@dp.callback_query(F.data.startswith("sell:"))
async def sell_yes(c: CallbackQuery, bot: Bot):
    if "sell" not in await perms_by_id(c.from_user.id):
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    _, pid, qty, price = c.data.split(":")
    pid, qty, price = int(pid), int(qty), int(price)
    uid = c.from_user.id
    p = await product_by_id(pid)
    t0, t1, _ = period("day")
    before = await seller_total(uid, t0, t1)
    await c.message.edit_reply_markup(reply_markup=None)
    if not p or not await record_sale(pid, qty, price, uid):
        await c.message.answer("❌ Qoldiq yetmadi, sotilmadi.")
        await c.answer()
        return
    await c.message.answer(f"✅ Sotildi: {p['name']} x{qty} = {money(price * qty)}")
    await c.answer()
    after = before + price * qty
    left = p["qty"] - qty
    staff = await staff_ids("recv")
    await notify(bot, staff, f"📢 {c.from_user.full_name} sotdi: {p['name']} x{qty}\n"
                 f"Narx: {money(price)} | Foyda: {money((price - p['cost']) * qty)}\nQoldiq: {left} ta", exclude=uid)
    if left <= await gs("low_stock"):
        await notify(bot, staff, f"⚠️ {p['name']} qoldig'i kam: {left} ta. Buyurtma qilish vaqti!")
    target, pct = await gs("bonus_target"), await gs("bonus_pct")
    if before < target <= after:
        await c.message.answer(f"🎉 Tabriklaymiz! Bugungi savdo {money(after)} ga yetdi, bonus ochildi "
                               f"({pct}%). Ko'proq sotsangiz, bonus ham oshadi!")
        await notify(bot, staff, f"🏆 {c.from_user.full_name} bugungi bonus chegarasiga yetdi: {money(after)}", exclude=uid)


@dp.message(F.text, StateFilter(default_state))
async def free_text(m: Message):
    perms = await perms_of(m.from_user)
    if not perms:
        await m.answer("Avval /start bosing va kirish kodini yuboring.")
        return
    text = (m.text or "").strip()
    p = await product_by_code(text)
    if p:
        await m.answer(product_card(p, "cost" in perms))
        return
    products = await all_products()
    codes = {x["code"] for x in products}
    data, ai_tried = None, False
    if ("sell" in perms or "ai" in perms) and await ai_ready():
        ai_tried = True
        lst = "\n".join(f"{x['code']} | {x['name']} | {x['price']}" for x in products[:300])
        data = await ai_json(PARSE_SYSTEM, f"TOVARLAR:\n{lst}\n\nFOYDALANUVCHI YOZDI: {text}",
                             lambda d: d.get("intent") != "sale" or str(d.get("code")) in codes)
    if data is None and "sell" in perms:
        data = offline_parse(text, products)
    intent = (data or {}).get("intent")
    if intent == "sale" and "sell" in perms and data.get("code"):
        p = await product_by_code(str(data["code"]))
        if p:
            try:
                qty = max(1, int(data.get("qty") or 1))
                price = int(float(data["price"])) if data.get("price") else None
            except (TypeError, ValueError):
                qty, price = 1, None
            await propose(m, perms, p, qty, price)
            return
    if intent == "ask" and "ai" in perms:
        await m.bot.send_chat_action(m.chat.id, "typing")
        ans = await ai_advice(text)
        await send_long(m, "🤖 " + ans if ans else await ai_failed_text())
        return
    if intent == "search" and data.get("code"):
        p = await product_by_code(str(data["code"]))
        if p:
            await m.answer(product_card(p, "cost" in perms))
            return
    found = await search_products(text)
    if found:
        await send_long(m, "\n\n".join(product_card(x, "cost" in perms) for x in found))
        return
    msg = "Topilmadi. Tovar kodi yoki nomini yozing."
    if ai_tried and data is None and "manage" in perms:
        msg += f"\n\n⚠️ AI javob bermadi: {ai_last_error[:200]}\n/ai_test bilan tekshiring."
    await m.answer(msg)


# ============================ AVTO HISOBOT ============================
async def scheduler(bot: Bot):
    while True:
        try:
            n = now()
            today = n.strftime("%Y-%m-%d")
            if n.hour >= await gs("report_hour") and await gs("last_report") != today:
                await set_setting("last_report", today)
                ids = await staff_ids("recv")
                kinds = ["day"] + (["week"] if n.weekday() == 6 else []) + (["prevmonth"] if n.day == 1 else [])
                for k in kinds:
                    await notify(bot, ids, await build_report(k))
                if await ai_ready():
                    adv = await ai_advice()
                    if adv:
                        await notify(bot, ids, "🤖 AI maslahati:\n\n" + adv)
        except Exception:
            logging.exception("scheduler xato")
        await asyncio.sleep(60)


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN kiritilmagan")
    await init_db()
    bot = Bot(BOT_TOKEN)
    task = asyncio.create_task(scheduler(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())import asyncio
import logging
import math

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup, default_state
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

import ai
import db
from config import ADMIN_ID, BOT_TOKEN

dp = Dispatcher(storage=MemoryStorage())

ROLE_NAMES = {"admin": "Admin", "seller": "Sotuvchi", "partner": "Hamkor"}


class Login(StatesGroup):
    code = State()


class AddProduct(StatesGroup):
    name = State()
    code = State()
    cost = State()
    price = State()
    qty = State()


# ---------- yordamchilar ----------
def money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " so'm"


def parse_money(text: str):
    t = text.lower().replace(" ", "").replace(",", "")
    mult = 1
    if t.endswith("k") or t.endswith("min"):
        mult = 1000
        t = t.rstrip("kmin")
    try:
        v = int(float(t) * mult)
        return v if v >= 0 else None
    except ValueError:
        return None


def menu(role: str):
    b = ReplyKeyboardBuilder()
    if role == "admin":
        for t in ("➕ Tovar qo'shish", "📦 Tovarlar", "👥 Foydalanuvchilar",
                  "🔑 Kod yaratish", "💾 Baza yuklab olish"):
            b.button(text=t)
        b.adjust(2)
    else:
        b.button(text="📦 Tovarlar")
    return b.as_markup(resize_keyboard=True)


async def role_of(tg_id: int):
    u = await db.get_user(tg_id)
    return u["role"] if u else None


def product_text(p, role):
    s = f"🏷 {p['name']}\nKod: {p['code']}\nNarxi: {money(p['price'])}\nQoldiq: {p['qty']} ta"
    if role == "admin":
        s += f"\nKelish narxi: {money(p['cost'])}\nFoyda (1 dona): {money(p['price'] - p['cost'])}"
    return s


# ---------- /start va login ----------
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    role = await role_of(m.from_user.id)
    if not role and m.from_user.id == ADMIN_ID:
        await db.add_user(m.from_user.id, m.from_user.full_name, "admin")
        role = "admin"
    if role:
        await m.answer(f"Xush kelibsiz, {m.from_user.first_name}! "
                       f"({ROLE_NAMES[role]})", reply_markup=menu(role))
    else:
        await m.answer("🔐 Kirish kodini yuboring:")
        await state.set_state(Login.code)


@dp.message(Login.code)
async def login(m: Message, state: FSMContext):
    role = await db.use_code(m.text or "", m.from_user.id)
    if not role:
        await m.answer("❌ Kod noto'g'ri yoki ishlatilgan. Qayta urinib ko'ring:")
        return
    await db.add_user(m.from_user.id, m.from_user.full_name, role)
    await state.clear()
    await m.answer(f"✅ Kirdingiz! Rolingiz: {ROLE_NAMES[role]}",
                   reply_markup=menu(role))


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    role = await role_of(m.from_user.id)
    await m.answer("Bekor qilindi.", reply_markup=menu(role) if role else None)


# ---------- admin: tovar qo'shish ----------
@dp.message(F.text == "➕ Tovar qo'shish", StateFilter(default_state))
async def add_start(m: Message, state: FSMContext):
    if await role_of(m.from_user.id) != "admin":
        return
    await state.set_state(AddProduct.name)
    await m.answer("Tovar nomi? (masalan: Apple chehol prozrachnik)\n"
                   "Bekor qilish: /cancel")


@dp.message(AddProduct.name)
async def add_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip())
    await state.set_state(AddProduct.code)
    await m.answer("Tovar kodi? (masalan: CH001)")


@dp.message(AddProduct.code)
async def add_code(m: Message, state: FSMContext):
    if await db.get_product_by_code(m.text):
        await m.answer("Bu kod band. Boshqa kod yozing:")
        return
    await state.update_data(code=m.text.strip().upper())
    await state.set_state(AddProduct.cost)
    await m.answer("Kelish narxi? (masalan: 20000 yoki 20k)")


@dp.message(AddProduct.cost)
async def add_cost(m: Message, state: FSMContext):
    v = parse_money(m.text or "")
    if v is None:
        await m.answer("Raqam yozing, masalan 20000 yoki 20k:")
        return
    await state.update_data(cost=v)
    await state.set_state(AddProduct.price)
    await m.answer("Sotilish narxi?")


@dp.message(AddProduct.price)
async def add_price(m: Message, state: FSMContext):
    v = parse_money(m.text or "")
    if v is None:
        await m.answer("Raqam yozing, masalan 35000 yoki 35k:")
        return
    await state.update_data(price=v)
    await state.set_state(AddProduct.qty)
    await m.answer("Nechta kirim qilindi?")


@dp.message(AddProduct.qty)
async def add_qty(m: Message, state: FSMContext):
    if not (m.text or "").strip().isdigit():
        await m.answer("Butun son yozing:")
        return
    d = await state.get_data()
    ok = await db.add_product(d["code"], d["name"], d["cost"], d["price"],
                              int(m.text))
    await state.clear()
    if ok:
        p = await db.get_product_by_code(d["code"])
        await m.answer("✅ Qo'shildi:\n\n" + product_text(p, "admin"))
    else:
        await m.answer("❌ Xatolik: kod band.")


# ---------- tovarlar ro'yxati ----------
@dp.message(F.text == "📦 Tovarlar", StateFilter(default_state))
async def products(m: Message):
    role = await role_of(m.from_user.id)
    if not role:
        return
    items = await db.list_products()
    if not items:
        await m.answer("Hozircha tovar yo'q.")
        return
    lines = []
    for p in items:
        line = f"{p['code']} | {p['name']} | {money(p['price'])} | {p['qty']} ta"
        if role == "admin":
            line += f" | kelish {money(p['cost'])}"
        lines.append(line)
    text = "\n".join(lines)
    for i in range(0, len(text), 3800):
        await m.answer(text[i:i + 3800])


# ---------- admin: foydalanuvchilar va kodlar ----------
@dp.message(F.text == "👥 Foydalanuvchilar", StateFilter(default_state))
async def users(m: Message):
    if await role_of(m.from_user.id) != "admin":
        return
    rows = await db.list_users()
    await m.answer("\n".join(
        f"{ROLE_NAMES[u['role']]}: {u['name']} ({u['tg_id']})" for u in rows))


@dp.message(F.text == "🔑 Kod yaratish", StateFilter(default_state))
async def code_menu(m: Message):
    if await role_of(m.from_user.id) != "admin":
        return
    b = InlineKeyboardBuilder()
    b.button(text="Sotuvchi", callback_data="newcode:seller")
    b.button(text="Hamkor (50% foyda)", callback_data="newcode:partner")
    b.adjust(1)
    await m.answer("Kim uchun kod yaratamiz?", reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("newcode:"))
async def code_make(c: CallbackQuery):
    if await role_of(c.from_user.id) != "admin":
        await c.answer()
        return
    role = c.data.split(":")[1]
    code = await db.create_code(role)
    await c.message.answer(
        f"🔑 {ROLE_NAMES[role]} uchun kod: <code>{code}</code>\n"
        "Bir marta ishlatiladi. Botga /start bosib shu kodni yuborsin.",
        parse_mode="HTML")
    await c.answer()


# ---------- baza ----------
@dp.message(F.text == "💾 Baza yuklab olish", StateFilter(default_state))
async def export_db(m: Message):
    if await role_of(m.from_user.id) != "admin":
        return
    await m.answer_document(FSInputFile(db.DB_PATH), caption="Baza nusxasi")


# ---------- sotuv: AI bilan ----------
def floor_price(p, sold30: int) -> int:
    """Eng past tavsiya narx. Tez ketadigan tovarga yumshoq, sekin ketadiganga qattiq."""
    if sold30 >= 5:
        pct = 0.05
    elif sold30 == 0:
        pct = 0.15
    else:
        pct = 0.10
    return math.ceil(p["cost"] * (1 + pct) / 500) * 500


async def propose(m: Message, role: str, p, qty: int, price):
    if price is None:
        price = p["price"]
    if p["qty"] < qty:
        await m.answer(f"❌ Omborda {p['qty']} ta qolgan, {qty} ta yetmaydi.")
        return
    if price < p["cost"]:
        await m.answer("❌ Bu narxda zarar bo'ladi. Bunday narxda sotib bo'lmaydi.")
        return
    sold30 = await db.sold_last_days(p["id"], 30)
    floor = floor_price(p, sold30)
    ok = price >= floor

    lines = [f"🏷 {p['name']} ({p['code']})", f"Soni: {qty} ta",
             f"Narx: {money(price)} (1 dona)"]
    if price != p["price"]:
        lines.append(f"Ro'yxat narxi: {money(p['price'])}")
    if sold30 >= 5:
        lines.append(f"🔥 Tez ketyapti (30 kunda {sold30} ta)")
    elif sold30 == 0:
        lines.append("🐢 Oxirgi 30 kunda sotilmagan")
    if role == "admin":
        lines.append(f"Kelish narxi: {money(p['cost'])}")
        lines.append(f"Foyda: {money((price - p['cost']) * qty)}")
    lines.append("")
    if ok:
        lines.append("✅ Bu narxda berish mumkin.")
    else:
        lines.append(f"⚠️ Narx past. Tavsiya etilgan eng past narx: {money(floor)}")

    b = InlineKeyboardBuilder()
    b.button(text="✅ Sotish" if ok else "⚠️ Baribir sotish",
             callback_data=f"sell:{p['id']}:{qty}:{price}")
    b.button(text="❌ Bekor", callback_data="sellno")
    b.adjust(2)
    await m.answer("\n".join(lines), reply_markup=b.as_markup())


@dp.callback_query(F.data == "sellno")
async def sell_no(c: CallbackQuery):
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Bekor qilindi")


@dp.callback_query(F.data.startswith("sell:"))
async def sell_yes(c: CallbackQuery, bot: Bot):
    role = await role_of(c.from_user.id)
    if role not in ("admin", "seller"):
        await c.answer()
        return
    _, pid, qty, price = c.data.split(":")
    pid, qty, price = int(pid), int(qty), int(price)
    p = await db.get_product(pid)
    if not p or not await db.record_sale(pid, qty, price, c.from_user.id):
        await c.message.edit_reply_markup(reply_markup=None)
        await c.message.answer("❌ Qoldiq yetmadi, sotilmadi.")
        await c.answer()
        return
    await c.message.edit_reply_markup(reply_markup=None)
    await c.message.answer(
        f"✅ Sotildi: {p['name']} x{qty} = {money(price * qty)}")
    await c.answer()
    if role != "admin" and ADMIN_ID:  # adminga xabar
        try:
            await bot.send_message(
                ADMIN_ID,
                f"📢 {c.from_user.full_name} sotdi: {p['name']} x{qty}\n"
                f"Narx: {money(price)} | Foyda: {money((price - p['cost']) * qty)}\n"
                f"Qoldiq: {p['qty'] - qty} ta")
        except Exception:
            pass


@dp.message(F.text, StateFilter(default_state))
async def lookup(m: Message):
    role = await role_of(m.from_user.id)
    if not role:
        await m.answer("Avval /start bosing va kod yuboring.")
        return
    p = await db.get_product_by_code(m.text)
    if p:
        await m.answer(product_text(p, role))
        return
    if ai.enabled() and role in ("admin", "seller"):
        data = await ai.parse_request(m.text, await db.list_products())
        if data and data.get("intent") == "sale" and data.get("code"):
            p = await db.get_product_by_code(str(data["code"]))
            if p:
                try:
                    qty = max(1, int(data.get("qty") or 1))
                    price = int(data["price"]) if data.get("price") else None
                except (TypeError, ValueError):
                    qty, price = 1, None
                await propose(m, role, p, qty, price)
                return
    found = await db.search_products(m.text)
    if not found:
        await m.answer("Topilmadi. Tovar kodi yoki nomini yozing.")
        return
    await m.answer("\n\n".join(product_text(p, role) for p in found))


async def main():
    logging.basicConfig(level=logging.INFO)
    await db.init()
    bot = Bot(BOT_TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
