import logging
import os
import secrets

import aiosqlite

import config

DB_PATH = config.DB_PATH


def _prepare_path():
    """Baza papkasini yaratadi. Yozib bo'lmasa, vaqtincha lokal faylga o'tadi."""
    global DB_PATH
    folder = os.path.dirname(DB_PATH)
    try:
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(DB_PATH, "a"):
            pass
    except OSError as e:
        logging.warning("%s ochilmadi (%s). Vaqtincha shop.db ishlatiladi. "
                        "Railway'da Volume ulang!", DB_PATH, e)
        DB_PATH = "shop.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY,
  name TEXT,
  role TEXT NOT NULL,              -- admin | seller | partner
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS codes(
  code TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  used_by INTEGER
);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  cost INTEGER NOT NULL,           -- kelish narxi
  price INTEGER NOT NULL,          -- sotilish narxi
  qty INTEGER NOT NULL DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sales(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL,
  qty INTEGER NOT NULL,
  cost INTEGER NOT NULL,           -- sotuv paytidagi kelish narxi
  price INTEGER NOT NULL,          -- sotuv paytidagi real narx
  seller_id INTEGER,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS expenses(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT,
  amount INTEGER NOT NULL,
  by_id INTEGER,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


async def init():
    _prepare_path()
    async with aiosqlite.connect(DB_PATH) as d:
        await d.executescript(SCHEMA)
        await d.commit()


async def _one(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        d.row_factory = aiosqlite.Row
        cur = await d.execute(sql, args)
        return await cur.fetchone()


async def _all(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        d.row_factory = aiosqlite.Row
        cur = await d.execute(sql, args)
        return await cur.fetchall()


async def _run(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as d:
        cur = await d.execute(sql, args)
        await d.commit()
        return cur.rowcount


# ---- users / login ----
async def get_user(tg_id):
    return await _one("SELECT * FROM users WHERE tg_id=?", (tg_id,))


async def add_user(tg_id, name, role):
    await _run("INSERT OR REPLACE INTO users(tg_id,name,role) VALUES(?,?,?)",
               (tg_id, name, role))


async def list_users():
    return await _all("SELECT * FROM users ORDER BY role, name")


async def create_code(role):
    code = secrets.token_hex(3).upper()  # masalan A1B2C3
    await _run("INSERT INTO codes(code,role) VALUES(?,?)", (code, role))
    return code


async def use_code(code, tg_id):
    """Kod to'g'ri va ishlatilmagan bo'lsa rolni qaytaradi."""
    row = await _one("SELECT * FROM codes WHERE code=? AND used_by IS NULL",
                     (code.strip().upper(),))
    if not row:
        return None
    await _run("UPDATE codes SET used_by=? WHERE code=?", (tg_id, row["code"]))
    return row["role"]


# ---- products ----
async def add_product(code, name, cost, price, qty):
    try:
        await _run(
            "INSERT INTO products(code,name,cost,price,qty) VALUES(?,?,?,?,?)",
            (code.strip().upper(), name.strip(), cost, price, qty))
        return True
    except aiosqlite.IntegrityError:
        return False


async def get_product_by_code(code):
    return await _one("SELECT * FROM products WHERE code=?",
                      (code.strip().upper(),))


async def search_products(text):
    return await _all(
        "SELECT * FROM products WHERE name LIKE ? ORDER BY name LIMIT 15",
        (f"%{text.strip()}%",))


async def list_products():
    return await _all("SELECT * FROM products ORDER BY name")


# ---- sotuv ----
async def record_sale(pid, qty, price, seller_id):
    """Qoldiqni kamaytiradi va sotuvni yozadi. Qoldiq yetmasa False."""
    async with aiosqlite.connect(DB_PATH) as d:
        cur = await d.execute(
            "UPDATE products SET qty=qty-? WHERE id=? AND qty>=?",
            (qty, pid, qty))
        if cur.rowcount == 0:
            return False
        await d.execute(
            "INSERT INTO sales(product_id,qty,cost,price,seller_id) "
            "SELECT id,?,cost,?,? FROM products WHERE id=?",
            (qty, price, seller_id, pid))
        await d.commit()
        return True


async def get_product(pid):
    return await _one("SELECT * FROM products WHERE id=?", (pid,))


async def sold_last_days(pid, days):
    row = await _one(
        "SELECT COALESCE(SUM(qty),0) AS n FROM sales "
        "WHERE product_id=? AND created_at >= datetime('now', ?)",
        (pid, f"-{days} days"))
    return row["n"]
