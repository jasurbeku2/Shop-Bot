import asyncio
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
from config import ADMIN_ID, BOT_TOKEN, DB_PATH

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
    await m.answer_document(FSInputFile(DB_PATH), caption="Baza nusxasi")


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
