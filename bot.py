# language: Python 3.11+, file: bot.py
# Магазин аккаунтов: inline, без Mini App и корзины, покупка = 1 шт.
# Админка: «Добавить аккаунт» — одним сообщением: Категория | Товар | Цена | Описание
#          + строки стока ниже. Категория/товар создаются на лету.
# Env: BOT_TOKEN, ADMIN_IDS, DB_PATH, TG_API_ID, TG_API_HASH

import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime

from dotenv import load_dotenv
load_dotenv()

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand, MenuButtonCommands
)
from telethon import TelegramClient
from telethon.sessions import StringSession

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN пуст — заполни env")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "5021557806").split(",") if x.strip()]
if not ADMIN_IDS:
    ADMIN_IDS = [5021557806]

DB_PATH = os.getenv("DB_PATH", "shop.db")

TG_API_ID = int(os.getenv("TG_API_ID", "2040"))
TG_API_HASH = os.getenv("TG_API_HASH", "b18441a1ff607e10a989891a5462e627")

TG_SERVICE_ID = 777000
_CODE_RE = re.compile(r"\b(\d{5})\b")
_CODE_LOOSE = re.compile(r"\b(\d{4,6})\b")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

BLUE_STYLE = {"bg_color": "#2EA6FF", "text_color": "#FFFFFF"}


def _btn(text: str, data: str | None = None, style: dict | None = None) -> InlineKeyboardButton:
    payload = {"text": text}
    if data is not None:
        payload["callback_data"] = data
    if style:
        payload["style"] = style
    try:
        return InlineKeyboardButton.model_validate(payload)
    except Exception:
        payload.pop("style", None)
        return InlineKeyboardButton.model_validate(payload)


# ---------------- DB ----------------

async def ensure_column(db, table: str, col: str, ddl: str):
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        cols = [r[1] for r in await cur.fetchall()]
    if col not in cols:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            price REAL NOT NULL,
            stock INTEGER DEFAULT 0,
            FOREIGN KEY(category_id) REFERENCES categories(id)
        );
        CREATE TABLE IF NOT EXISTS stock_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            session_str TEXT NOT NULL,
            phone TEXT DEFAULT '',
            password_2fa TEXT DEFAULT '',
            label TEXT DEFAULT '',
            sold INTEGER DEFAULT 0,
            FOREIGN KEY(product_id) REFERENCES products(id)
        );
        CREATE INDEX IF NOT EXISTS idx_stock_product ON stock_items(product_id, sold);
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            status TEXT DEFAULT 'awaiting_payment',
            total REAL NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS order_bundles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            stock_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tg_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_str TEXT NOT NULL UNIQUE,
            phone TEXT DEFAULT '',
            country TEXT DEFAULT '',
            note TEXT DEFAULT '',
            api_id INTEGER DEFAULT 0,
            api_hash TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        );
        """)
        await ensure_column(db, "stock_items", "phone", "TEXT DEFAULT ''")
        await ensure_column(db, "stock_items", "password_2fa", "TEXT DEFAULT ''")
        await ensure_column(db, "tg_accounts", "api_id", "INTEGER DEFAULT 0")
        await ensure_column(db, "tg_accounts", "api_hash", "TEXT DEFAULT ''")
        await db.commit()


async def db_fetchall(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            return await cur.fetchall()


async def db_fetchone(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cur:
            return await cur.fetchone()


async def db_exec(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(query, params)
        await db.commit()


# ---------------- settings + API ----------------

async def get_setting(key: str, default: str = "") -> str:
    row = await db_fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


async def set_setting(key: str, value: str):
    await db_exec(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value)
    )


async def resolve_api(row=None):
    gid = (await get_setting("tg_api_id", "")).strip()
    ghash = (await get_setting("tg_api_hash", "")).strip()
    api_id = int(gid) if gid.isdigit() and int(gid) > 0 else TG_API_ID
    api_hash = ghash if ghash else TG_API_HASH
    if row is not None:
        try:
            if row["api_id"] and int(row["api_id"]) > 0:
                api_id = int(row["api_id"])
        except Exception:
            pass
        try:
            if row["api_hash"]:
                api_hash = row["api_hash"]
        except Exception:
            pass
    return api_id, api_hash


# ---------------- helpers ----------------

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def mask(s: str) -> str:
    if not s:
        return "—"
    if len(s) <= 10:
        return s
    return s[:6] + "…" + s[-4:]


def main_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Каталог", callback_data="catalog")],
        [
            InlineKeyboardButton(text="📦 Мои заказы", callback_data="my_orders"),
            _btn("👤 Профиль", "profile", style=BLUE_STYLE),
        ],
        [InlineKeyboardButton(text="❓ Помощь", callback_data="help")],
    ])


async def admin_summary() -> str:
    cats = await db_fetchone("SELECT COUNT(*) AS n FROM categories")
    prods = await db_fetchone("SELECT COUNT(*) AS n FROM products")
    stock = await db_fetchone("SELECT COALESCE(SUM(stock),0) AS n FROM products")
    orders = await db_fetchone("SELECT COUNT(*) AS n FROM orders")
    pending = await db_fetchone(
        "SELECT COUNT(*) AS n FROM orders WHERE status='awaiting_confirmation'"
    )
    return (
        "🔧 <b>Админ-панель</b>\n\n"
        "📊 <b>Сводка</b>\n"
        f"📂 Категорий: <b>{cats['n']}</b>\n"
        f"🛍 Товаров: <b>{prods['n']}</b>\n"
        f"📦 В наличии: <b>{stock['n']}</b>\n"
        f"🧾 Заказов: <b>{orders['n']}</b> · ждут: <b>{pending['n']}</b>\n\n"
        "Выбери раздел 👇"
    )


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="adm_add_acc")],
        [
            InlineKeyboardButton(text="📦 Товары", callback_data="adm_products"),
            InlineKeyboardButton(text="🧾 Заказы", callback_data="adm_orders"),
        ],
        [
            InlineKeyboardButton(text="👤 Аккаунты TG", callback_data="adm_tg"),
            InlineKeyboardButton(text="⚙️ API", callback_data="adm_api"),
        ],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back_main")],
    ])


def extract_code(text: str) -> str | None:
    if not text:
        return None
    m = _CODE_RE.search(text) or _CODE_LOOSE.search(text)
    return m.group(1) if m else None


def parse_header(line: str):
    """Категория | Товар | Цена | Описание(опц.)  →  (cat, prod, price, desc) | None"""
    parts = [p.strip() for p in (line or "").split("|")]
    if len(parts) < 3:
        return None
    cat_name, prod_name, price_raw = parts[0], parts[1], parts[2]
    if not cat_name or not prod_name:
        return None
    try:
        price = float(price_raw.replace(",", "."))
    except ValueError:
        return None
    desc = "|".join(parts[3:]).strip() if len(parts) > 3 else ""
    if desc == "-":
        desc = ""
    return cat_name, prod_name, price, desc


def parse_stock_lines(text: str):
    parsed = []
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        parts = [p.strip() for p in ln.split("|")]
        sess = parts[0] if parts else ""
        phone = ""
        p2fa = ""
        label = ""
        if len(parts) == 2:
            label = parts[1]
        elif len(parts) == 3:
            phone, p2fa = parts[1], parts[2]
        elif len(parts) >= 4:
            phone, p2fa = parts[1], parts[2]
            label = "|".join(parts[3:])
        parsed.append((sess, phone, p2fa, label))
    return parsed


async def insert_stock(pid: int, parsed):
    seen, to_insert = set(), []
    for sess, phone, p2fa, label in parsed:
        if not sess or sess in seen:
            continue
        seen.add(sess)
        to_insert.append((sess, phone, p2fa, label))

    added, skipped = 0, 0
    for sess, phone, p2fa, label in to_insert:
        exists = await db_fetchone(
            "SELECT id FROM stock_items WHERE product_id=? AND session_str=?", (pid, sess)
        )
        if exists:
            skipped += 1
            continue
        await db_exec(
            "INSERT INTO stock_items(product_id, session_str, phone, password_2fa, label) "
            "VALUES(?,?,?,?,?)",
            (pid, sess, phone, p2fa, label)
        )
        added += 1

    await db_exec(
        "UPDATE products SET stock = "
        "(SELECT COUNT(*) FROM stock_items WHERE product_id=? AND sold=0) WHERE id=?",
        (pid, pid)
    )
    dupes = len(parsed) - len(seen)
    return added, skipped + dupes


BULK_TEMPLATE = (
    "➕ <b>Добавить аккаунт</b>\n\n"
    "Кидай <b>одним сообщением</b>: первая строка — шапка, дальше — сток.\n\n"
    "Формат:\n"
    "<code>Категория | Товар | Цена | Описание</code>\n"
    "<code>session|phone|2fa|метка</code>\n"
    "<code>session|phone|2fa|метка</code>\n"
    "…\n\n"
    "Пример:\n"
    "<code>Индонезия | Premium 2024 | 200 | Свежий аккаунт</code>\n"
    "<code>1AZWar...|17423840168|angelsotko</code>\n\n"
    "• Описание можно не писать или поставить <code>-</code>.\n"
    "• В стоке достаточно одной сессии: <code>session</code>.\n"
    "• Категория и товар создадутся сами, если их нет.\n"
    "• Дубли по сессии внутри товара отброшу."
)


# ---------------- Telethon ----------------

async def _service_msgs(client, limit: int = 5):
    try:
        return await client.get_messages(TG_SERVICE_ID, limit=limit)
    except Exception:
        try:
            async for d in client.iter_dialogs():
                if d.id == TG_SERVICE_ID:
                    return await client.get_messages(d.entity, limit=limit)
        except Exception:
            pass
        return []


async def tg_read_last_code(session_str: str, api_id: int, api_hash: str):
    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return None, "сессия мёртвая (разлогинен)"
        msgs = await _service_msgs(client, limit=10)
        for msg in msgs:
            code = extract_code(msg.text or "")
            if code:
                return code, None
        return None, "кодов в чате нет"
    except Exception as e:
        return None, f"ошибка: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def tg_wait_code(session_str: str, after_ts: float, api_id: int, api_hash: str,
                       timeout: int = 120, interval: int = 3):
    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return None, "сессия мёртвая (разлогинен)"
        deadline = time.time() + timeout
        while time.time() < deadline:
            msgs = await _service_msgs(client, limit=8)
            for msg in msgs:
                ts = msg.date.timestamp() if msg.date else 0
                if ts < after_ts - 5:
                    continue
                code = extract_code(msg.text or "")
                if code:
                    return code, None
            await asyncio.sleep(interval)
        return None, "код не пришёл за отведённое время"
    except Exception as e:
        return None, f"ошибка: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ---------------- FSM ----------------

class AddAccStates(StatesGroup):
    bulk = State()   # шапка + сток одним сообщением
    lines = State()  # только сток, для конкретного товара (кнопка из карточки)


class TgStates(StatesGroup):
    add_accounts = State()
    set_api_id = State()
    set_api_hash = State()


class ApiStates(StatesGroup):
    set_id = State()
    set_hash = State()


# ---------------- /start, /admin ----------------

@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("👋 <b>Магазин аккаунтов</b>\nВыбери раздел:", reply_markup=main_kb())


@dp.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    await m.answer(await admin_summary(), reply_markup=admin_kb())


@dp.callback_query(F.data == "adm_main")
async def cb_adm_main(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await c.message.edit_text(await admin_summary(), reply_markup=admin_kb())
    await c.answer()


@dp.callback_query(F.data == "help")
async def cb_help(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text = (
        "❓ <b>Помощь</b>\n\n"
        "1. «🛒 Каталог» → категория → товар.\n"
        "2. Нажми «💳 Купить» — заказ на 1 шт создан.\n"
        "3. После оплаты нажми «✅ Я оплатил».\n"
        "4. Админ подтвердит — придут номер и 2FA.\n"
        "5. Введи номер на сервисе и нажми «🔑 Получить код входа»."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data == "back_main")
async def cb_back(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Главное меню:", reply_markup=main_kb())
    await c.answer()


@dp.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = c.from_user.id
    orders = await db_fetchall(
        "SELECT id, status, total, created_at FROM orders WHERE user_id=? ORDER BY id", (uid,)
    )
    paid = [o for o in orders if o["status"] == "paid"]
    spent = sum(float(o["total"]) for o in paid)
    first = orders[0]["created_at"][:10] if orders else "—"
    u = c.from_user
    name = html.escape((u.full_name or "").strip() or "—")
    uname = f"@{html.escape(u.username)}" if u.username else "—"
    text = (
        "👤 <b>Профиль</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📛 Имя: {name}\n"
        f"🔗 Юзернейм: {uname}\n\n"
        f"🧾 Заказов: <b>{len(orders)}</b>\n"
        f"✅ Оплачено: <b>{len(paid)}</b>\n"
        f"💰 Потрачено: <b>{spent:.0f}$</b>\n"
        f"📅 С нами с: <b>{first}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


# ---------------- каталог (покупатель) ----------------

@dp.callback_query(F.data == "catalog")
async def cb_catalog(c: CallbackQuery):
    cats = await db_fetchall("""
        SELECT c.id, c.name, COALESCE(SUM(p.stock),0) AS s
        FROM categories c
        LEFT JOIN products p ON p.category_id = c.id AND p.stock > 0
        GROUP BY c.id
        HAVING s > 0
        ORDER BY c.id
    """)
    if not cats:
        await c.message.edit_text("Каталог пуст.", reply_markup=main_kb())
        await c.answer()
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{r['name']} · {r['s']} шт.",
            callback_data=f"cat:{r['id']}"
        )] for r in cats
    ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")]])
    await c.message.edit_text("📂 <b>Категории:</b>", reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("cat:"))
async def cb_category(c: CallbackQuery):
    cat_id = int(c.data.split(":")[1])
    cat = await db_fetchone("SELECT name FROM categories WHERE id=?", (cat_id,))
    prods = await db_fetchall(
        "SELECT id, name, price, stock FROM products "
        "WHERE category_id=? AND stock > 0 ORDER BY id", (cat_id,)
    )
    if not prods:
        await c.message.edit_text(
            "В категории нет товаров в наличии.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="catalog")]
            ])
        )
        await c.answer()
        return
    rows = [[InlineKeyboardButton(
        text=f"{p['name']} — {p['price']:.0f}$ · {p['stock']} шт.",
        callback_data=f"prod:{p['id']}"
    )] for p in prods]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="catalog")])
    title = f"🛍 <b>{html.escape(cat['name'])}</b>" if cat else "🛍 <b>Товары</b>"
    await c.message.edit_text(title, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data.startswith("prod:"))
async def cb_product(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Товар не найден", show_alert=True)
        return

    if int(p["stock"] or 0) > 0:
        lines = [f"<b>{html.escape(p['name'])}</b>"]
        if (p["description"] or "").strip():
            lines.append(f"\n<i>{html.escape(p['description'].strip())}</i>")
        lines.append(f"\n💵 Цена: <b>{p['price']:.0f}$</b>")
        lines.append(f"📦 В наличии: <b>{p['stock']}</b>")
        text = "\n".join(lines)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"💳 Купить · {p['price']:.0f}$",
                callback_data=f"buy:{pid}"
            )],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"cat:{p['category_id']}")]
        ])
    else:
        text = f"<b>{html.escape(p['name'])}</b>\n\n❌ Товар распродан."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"cat:{p['category_id']}")]
        ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(c: CallbackQuery, state: FSMContext):
    await state.clear()
    pid = int(c.data.split(":")[1])
    uid = c.from_user.id
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Товар не найден", show_alert=True)
        return
    if int(p["stock"] or 0) < 1:
        await c.answer("Нет в наличии", show_alert=True)
        return

    price = float(p["price"])
    await db_exec(
        "INSERT INTO orders(user_id, status, total, created_at) VALUES(?,?,?,?)",
        (uid, "awaiting_payment", price, datetime.utcnow().isoformat())
    )
    order = await db_fetchone("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,))
    await db_exec(
        "INSERT INTO order_items(order_id, product_id, name, quantity, price) VALUES(?,?,?,?,?)",
        (order["id"], pid, p["name"], 1, price)
    )

    text = (
        f"🧾 Заказ <b>#{order['id']}</b> создан.\n\n"
        f"• {html.escape(p['name'])} ×1 — {price:.0f}$\n\n"
        f"Сумма: <b>{price:.0f}$</b>\n\n"
        "После оплаты нажми «Я оплатил» — админ подтвердит заказ и выдаст данные для входа."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Я оплатил", callback_data=f"paid:{order['id']}")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery):
    await c.answer()


@dp.callback_query(F.data.startswith("paid:"))
async def cb_paid(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        await c.answer("Заказ не найден", show_alert=True)
        return
    await db_exec("UPDATE orders SET status='awaiting_confirmation' WHERE id=?", (oid,))
    items = await db_fetchall("SELECT name, quantity, price FROM order_items WHERE order_id=?", (oid,))
    lines = "\n".join(f"• {it['name']} ×{it['quantity']} — {it['price']*it['quantity']:.0f}$" for it in items)
    admin_text = (
        f"🔔 <b>Оплата заявлена</b>\n"
        f"Заказ #{oid}, юзер <code>{order['user_id']}</code>\n"
        f"Сумма: <b>{order['total']:.0f}$</b>\n\n{lines}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"adm_confirm:{oid}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_reject:{oid}")]
    ])
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, admin_text, reply_markup=kb)
        except Exception:
            pass
    await c.message.edit_text(
        f"✅ Заявка по заказу #{oid} отправлена. Жди подтверждения.",
        reply_markup=main_kb()
    )
    await c.answer()


@dp.callback_query(F.data == "my_orders")
async def cb_my_orders(c: CallbackQuery):
    orders = await db_fetchall(
        "SELECT id, status, total FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 20",
        (c.from_user.id,)
    )
    if not orders:
        await c.message.edit_text("Заказов нет.", reply_markup=main_kb())
        await c.answer()
        return
    status_map = {
        "awaiting_payment": "⏳ ожидает оплаты",
        "awaiting_confirmation": "🕓 на проверке",
        "paid": "✅ оплачен",
        "rejected": "❌ отклонён",
    }
    rows = []
    for o in orders:
        label = f"#{o['id']} — {status_map.get(o['status'], o['status'])} — {o['total']:.0f}$"
        if o["status"] == "paid":
            rows.append([
                InlineKeyboardButton(text=label, callback_data="noop"),
                InlineKeyboardButton(text="🔑 Код", callback_data=f"reqcode:{o['id']}")
            ])
        else:
            rows.append([InlineKeyboardButton(text=label, callback_data="noop")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")])
    await c.message.edit_text("📦 <b>Твои заказы:</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


async def _order_bundles(oid: int, uid: int):
    order = await db_fetchone(
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='paid'", (oid, uid)
    )
    if not order:
        return None, None
    rows = await db_fetchall("""
        SELECT si.* FROM order_bundles ob
        JOIN stock_items si ON si.id = ob.stock_id
        WHERE ob.order_id=? ORDER BY ob.id
    """, (oid,))
    return order, rows


@dp.callback_query(F.data.startswith("reqcode:"))
async def cb_reqcode(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    uid = c.from_user.id
    order, bundles = await _order_bundles(oid, uid)
    if not order or not bundles:
        await c.answer("Нет оплаченного заказа или данных", show_alert=True)
        return
    if len(bundles) == 1:
        await _do_code_lookup(c.message.chat.id, bundles[0], c)
        await c.answer()
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"📱 {b['phone'] or 'номер #' + str(b['id'])}",
            callback_data=f"getcode:{oid}:{b['id']}"
        )] for b in bundles
    ])
    await c.message.edit_text("Выбери номер, для которого нужен код:", reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("getcode:"))
async def cb_getcode(c: CallbackQuery):
    _, oid_s, sid_s = c.data.split(":")
    oid, sid = int(oid_s), int(sid_s)
    order, bundles = await _order_bundles(oid, c.from_user.id)
    if not order or not bundles:
        await c.answer("Нет доступа", show_alert=True)
        return
    b = next((x for x in bundles if x["id"] == sid), None)
    if not b:
        await c.answer("Аккаунт не из этого заказа", show_alert=True)
        return
    await _do_code_lookup(c.message.chat.id, b, c)
    await c.answer()


async def _do_code_lookup(chat_id: int, bundle, c: CallbackQuery):
    status = await bot.send_message(chat_id, f"⏳ Ищу код входа для {bundle['phone'] or 'аккаунта'}…")
    api_id, api_hash = await resolve_api(None)
    after_ts = time.time() - 300
    code, err = await tg_wait_code(bundle["session_str"], after_ts, api_id, api_hash,
                                   timeout=120, interval=3)
    if code:
        await status.edit_text(
            f"🔑 <b>Код входа</b> для {bundle['phone'] or 'аккаунта'}:\n"
            f"<code>{code}</code>\n\n"
            "Действует пару минут. Если не подошёл — нажми ещё раз после нового запроса."
        )
    else:
        await status.edit_text(
            f"❌ Код не получен: {err}\n"
            "Убедись, что ввод номера уже запущен, и нажми «🔑 Код» ещё раз."
        )


# ---------------- админ: «Добавить аккаунт» одним сообщением ----------------

@dp.callback_query(F.data == "adm_add_acc")
async def cb_adm_add_acc(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await state.set_state(AddAccStates.bulk)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")]
    ])
    await c.message.edit_text(BULK_TEMPLATE, reply_markup=kb)
    await c.answer()


@dp.message(AddAccStates.bulk)
async def msg_bulk(m: Message, state: FSMContext):
    raw = (m.text or "").strip("\n")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        await m.answer("Пусто. Пришли шапку + сток одним сообщением:")
        return

    header = parse_header(lines[0])
    if not header:
        await m.answer(
            "❌ Не понял первую строку.\n\nНужно:\n"
            "<code>Категория | Товар | Цена | Описание</code>\n"
            "Цена — число. Описание можно не указывать."
        )
        return

    cat_name, prod_name, price, desc = header
    stock_lines = lines[1:]

    # категория
    cat = await db_fetchone(
        "SELECT * FROM categories WHERE LOWER(name)=LOWER(?)", (cat_name,)
    )
    if cat:
        cat_id = cat["id"]
        cat_created = False
    else:
        await db_exec("INSERT INTO categories(name) VALUES(?)", (cat_name,))
        cat = await db_fetchone(
            "SELECT * FROM categories WHERE LOWER(name)=LOWER(?) ORDER BY id DESC LIMIT 1",
            (cat_name,)
        )
        cat_id = cat["id"]
        cat_created = True

    # товар
    prod = await db_fetchone(
        "SELECT * FROM products WHERE category_id=? AND LOWER(name)=LOWER(?)",
        (cat_id, prod_name)
    )
    if prod:
        prod_id = prod["id"]
        prod_created = False
        new_desc = desc if desc else (prod["description"] or "")
        await db_exec(
            "UPDATE products SET price=?, description=? WHERE id=?",
            (price, new_desc, prod_id)
        )
    else:
        await db_exec(
            "INSERT INTO products(category_id, name, description, price, stock) VALUES(?,?,?,?,0)",
            (cat_id, prod_name, desc, price)
        )
        prod = await db_fetchone(
            "SELECT * FROM products WHERE category_id=? AND LOWER(name)=LOWER(?) "
            "ORDER BY id DESC LIMIT 1",
            (cat_id, prod_name)
        )
        prod_id = prod["id"]
        prod_created = True

    # сток
    parsed = parse_stock_lines("\n".join(stock_lines))
    if parsed:
        added, skipped = await insert_stock(prod_id, parsed)
    else:
        added, skipped = 0, 0

    fresh = await db_fetchone("SELECT stock FROM products WHERE id=?", (prod_id,))
    await state.clear()

    parts = ["✅ <b>Готово</b>", ""]
    parts.append(f"📂 Категория: <b>{html.escape(cat_name)}</b>" + (" · новая" if cat_created else ""))
    parts.append(f"🛍 Товар: <b>{html.escape(prod_name)}</b>" + (" · новый" if prod_created else " · обновлён"))
    parts.append(f"💵 Цена: <b>{price:.0f}$</b>")
    if desc:
        parts.append(f"📝 Описание: <i>{html.escape(desc)}</i>")
    parts.append("")
    parts.append(f"📥 Добавлено: <b>{added}</b>")
    parts.append(f"⏭ Пропущено: <b>{skipped}</b>")
    parts.append(f"📦 В наличии: <b>{fresh['stock']}</b>")

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить ещё", callback_data="adm_add_acc")],
        [InlineKeyboardButton(text="📦 К товару", callback_data=f"adm_prod_view:{prod_id}")],
        [InlineKeyboardButton(text="⬅️ В админку", callback_data="adm_main")],
    ])
    await m.answer("\n".join(parts), reply_markup=kb)


# ---------------- админ: долив стока в конкретный товар ----------------

@dp.callback_query(F.data.startswith("adm_stock_this:"))
async def cb_adm_stock_this(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Не найден", show_alert=True)
        return
    await state.update_data(prod_id=pid, prod_name_show=p["name"])
    await state.set_state(AddAccStates.lines)
    await c.message.edit_text(
        f"📥 <b>Добавить сток</b>\n\nТовар: <b>{html.escape(p['name'])}</b>\n\n"
        "Кидай строки — <b>одна строка = один аккаунт</b>.\n\n"
        "Формат:\n"
        "<code>session_string|+62851...|пароль2FA|метка</code>\n"
        "или коротко: <code>session_string</code>\n\n"
        "Дубли по сессии отброшу."
    )
    await c.answer()


@dp.message(AddAccStates.lines)
async def msg_stock_lines(m: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("prod_id")
    if not pid:
        await state.clear()
        await m.answer("Сессия сброшена. Начни: /admin → «➕ Добавить аккаунт».")
        return
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await state.clear()
        await m.answer("Товар не найден. Начни заново.")
        return

    parsed = parse_stock_lines(m.text or "")
    if not parsed:
        await m.answer("Не распознал строки. Формат: <code>session|phone|2fa|label</code>")
        return

    added, skipped = await insert_stock(pid, parsed)
    fresh = await db_fetchone("SELECT stock FROM products WHERE id=?", (pid,))
    await state.clear()
    await m.answer(
        f"✅ Готово\n\n"
        f"🛍 Товар: <b>{html.escape(p['name'])}</b>\n"
        f"📥 Добавлено: <b>{added}</b>\n"
        f"⏭ Пропущено: <b>{skipped}</b>\n"
        f"📦 Теперь в наличии: <b>{fresh['stock']}</b>",
        reply_markup=admin_kb()
    )


# ---------------- админ: просмотр товаров ----------------

@dp.callback_query(F.data == "adm_products")
async def cb_adm_products(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    cats = await db_fetchone("SELECT COUNT(*) AS n FROM categories")
    prods = await db_fetchone("SELECT COUNT(*) AS n FROM products")
    stock = await db_fetchone("SELECT COALESCE(SUM(stock),0) AS n FROM products")
    sold = await db_fetchone("SELECT COUNT(*) AS n FROM stock_items WHERE sold=1")
    text = (
        "📦 <b>Товары</b>\n\n"
        f"📂 Категорий: <b>{cats['n']}</b>\n"
        f"🛍 Товаров: <b>{prods['n']}</b>\n"
        f"📦 В наличии: <b>{stock['n']}</b>\n"
        f"✅ Продано: <b>{sold['n']}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🗂 Категории", callback_data="adm_cats_list"),
            InlineKeyboardButton(text="🧾 Все товары", callback_data="adm_prods_list"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")],
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data == "adm_cats_list")
async def cb_adm_cats_list(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    rows_db = await db_fetchall("""
        SELECT c.id, c.name, COUNT(p.id) AS n, COALESCE(SUM(p.stock),0) AS s
        FROM categories c
        LEFT JOIN products p ON p.category_id = c.id
        GROUP BY c.id ORDER BY c.id
    """)
    text = "📂 <b>Категории</b>\n\nВыбери категорию:" if rows_db else "📂 <b>Категории</b>\n\nПусто."
    rows = [[InlineKeyboardButton(
        text=f"{r['name']} · {r['n']} тов. · {r['s']} шт.",
        callback_data=f"adm_cat_view:{r['id']}"
    )] for r in rows_db]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_products")])
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data.startswith("adm_cat_view:"))
async def cb_adm_cat_view(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    cid = int(c.data.split(":")[1])
    cat = await db_fetchone("SELECT * FROM categories WHERE id=?", (cid,))
    if not cat:
        await c.answer("Категория не найдена", show_alert=True)
        return
    prods = await db_fetchall(
        "SELECT id, name, price, stock FROM products WHERE category_id=? ORDER BY id", (cid,)
    )
    text = (
        f"📂 <b>{html.escape(cat['name'])}</b>\n\n"
        f"🛍 Товаров: <b>{len(prods)}</b>\n"
        f"📦 В наличии: <b>{sum(int(p['stock'] or 0) for p in prods)}</b>"
    )
    rows = [[InlineKeyboardButton(
        text=f"{p['name']} — {p['price']:.0f}$ · {p['stock']} шт.",
        callback_data=f"adm_prod_view:{p['id']}"
    )] for p in prods]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_cats_list")])
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data == "adm_prods_list")
async def cb_adm_prods_list(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    prods = await db_fetchall("""
        SELECT p.id, p.name, p.price, p.stock, COALESCE(c.name,'') AS cat
        FROM products p LEFT JOIN categories c ON c.id = p.category_id
        ORDER BY p.id
    """)
    text = "🧾 <b>Все товары</b>\n\nВыбери товар:" if prods else "🧾 <b>Все товары</b>\n\nПусто."
    rows = [[InlineKeyboardButton(
        text=f"{p['name']} — {p['price']:.0f}$ · {p['stock']} шт." +
             (f" · {p['cat']}" if p['cat'] else ""),
        callback_data=f"adm_prod_view:{p['id']}"
    )] for p in prods]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_products")])
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@dp.callback_query(F.data.startswith("adm_prod_view:"))
async def cb_adm_prod_view(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("""
        SELECT p.*, COALESCE(c.name,'') AS cat
        FROM products p LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.id=?
    """, (pid,))
    if not p:
        await c.answer("Не найден", show_alert=True)
        return
    sold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=1", (pid,)
    )
    unsold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0", (pid,)
    )
    text = (
        f"🧾 <b>{html.escape(p['name'])}</b>\n\n"
        f"📂 Категория: <b>{html.escape(p['cat'] or '—')}</b>\n"
        f"📝 Описание: {html.escape(p['description'] or '—')}\n"
        f"💵 Цена: <b>{p['price']:.0f}$</b>\n\n"
        f"📦 В наличии: <b>{unsold['n']}</b>\n"
        f"✅ Продано: <b>{sold['n']}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Добавить сток", callback_data=f"adm_stock_this:{pid}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm_cat_view:{p['category_id']}")],
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


# ---------------- админ: заказы ----------------

@dp.callback_query(F.data == "adm_orders")
async def cb_adm_orders(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    orders = await db_fetchall("SELECT * FROM orders ORDER BY id DESC LIMIT 20")
    if not orders:
        await c.message.edit_text(
            "🧾 <b>Заказы</b>\n\nПусто.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")]
            ])
        )
        await c.answer()
        return
    lines = [f"#{o['id']} — {o['status']} — {o['total']:.0f}$ — user {o['user_id']}" for o in orders]
    await c.message.edit_text(
        "🧾 <b>Заказы:</b>\n\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")]
        ])
    )
    await c.answer()


@dp.callback_query(F.data.startswith("adm_confirm:"))
async def cb_adm_confirm(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    oid = int(c.data.split(":")[1])
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order or order["status"] == "paid":
        await c.answer("Уже обработан", show_alert=True)
        return
    items = await db_fetchall("SELECT * FROM order_items WHERE order_id=?", (oid,))

    for it in items:
        have = await db_fetchone(
            "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0",
            (it["product_id"],)
        )
        if have["n"] < it["quantity"]:
            await c.answer(
                f"Не хватает стока: {it['name']} нужно {it['quantity']}, есть {have['n']}",
                show_alert=True
            )
            return

    await bot.send_message(order["user_id"], f"✅ Оплата по заказу #{oid} подтверждена. Данные для входа:")

    for it in items:
        rows = await db_fetchall(
            "SELECT * FROM stock_items WHERE product_id=? AND sold=0 ORDER BY id LIMIT ?",
            (it["product_id"], it["quantity"])
        )
        for row in rows:
            lines = ["📱 <b>Данные для входа</b>"]
            lines.append(f"Номер: <code>{row['phone'] or '—'}</code>")
            if row["password_2fa"]:
                lines.append(f"Пароль 2FA: <code>{row['password_2fa']}</code>")
            lines.append("")
            lines.append("Введи номер на сервисе. Когда придёт код — нажми кнопку ниже.")
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="🔑 Получить код входа",
                    callback_data=f"getcode:{oid}:{row['id']}"
                )]
            ])
            await bot.send_message(order["user_id"], "\n".join(lines), reply_markup=kb)
            await db_exec("UPDATE stock_items SET sold=1 WHERE id=?", (row["id"],))
            await db_exec("INSERT INTO order_bundles(order_id, stock_id) VALUES(?,?)", (oid, row["id"]))
        await db_exec(
            "UPDATE products SET stock = MAX(stock - ?, 0) WHERE id=?",
            (it["quantity"], it["product_id"])
        )

    await db_exec("UPDATE orders SET status='paid' WHERE id=?", (oid,))
    await c.message.edit_text(f"Заказ #{oid} подтверждён, данные для входа отправлены.")
    await c.answer()


@dp.callback_query(F.data.startswith("adm_reject:"))
async def cb_adm_reject(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    oid = int(c.data.split(":")[1])
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    await db_exec("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
    if order:
        await bot.send_message(order["user_id"], f"❌ Оплата по заказу #{oid} отклонена. Свяжись с админом.")
    await c.message.edit_text(f"Заказ #{oid} отклонён.")
    await c.answer()


# ---------------- админ: TG-аккаунты ----------------

def tg_list_kb(rows):
    kb = []
    for r in rows:
        label = f"#{r['id']} {r['country'] or '?'} {r['phone'] or ''}".strip()
        kb.append([InlineKeyboardButton(text=label, callback_data=f"tg_card:{r['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Добавить аккаунты", callback_data="tg_add")])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def tg_card_kb(aid: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Получить код входа", callback_data=f"tg_get:{aid}")],
        [InlineKeyboardButton(text="📖 Последний код", callback_data=f"tg_last:{aid}"),
         InlineKeyboardButton(text="⚙️ API", callback_data=f"tg_api:{aid}")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"tg_del:{aid}")],
        [InlineKeyboardButton(text="⬅️ К списку", callback_data="adm_tg")]
    ])


async def tg_card_text(row) -> str:
    eff_id, eff_hash = await resolve_api(row)
    own_id = int(row["api_id"] or 0)
    own_hash = row["api_hash"] or ""
    api_line = f"API ID: <code>{eff_id}</code> ({'свой' if own_id else 'глобальный'})"
    hash_line = f"API Hash: <code>{mask(eff_hash)}</code> ({'свой' if own_hash else 'глобальный'})"
    return (
        f"👤 <b>Аккаунт #{row['id']}</b>\n"
        f"Страна: {row['country'] or '-'}\n"
        f"Номер: <code>{row['phone'] or '-'}</code>\n"
        f"Заметка: {row['note'] or '-'}\n\n"
        f"{api_line}\n{hash_line}"
    )


@dp.callback_query(F.data == "adm_tg")
async def cb_adm_tg(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    rows = await db_fetchall("SELECT * FROM tg_accounts ORDER BY id DESC LIMIT 30")
    if not rows:
        await c.message.edit_text("👤 <b>Аккаунты TG</b>\n\nПока пусто.", reply_markup=tg_list_kb([]))
        await c.answer()
        return
    await c.message.edit_text(f"👤 <b>Аккаунты TG</b> ({len(rows)}):", reply_markup=tg_list_kb(rows))
    await c.answer()


@dp.callback_query(F.data == "tg_add")
async def cb_tg_add(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.set_state(TgStates.add_accounts)
    await c.message.edit_text(
        "➕ Кидай аккаунты — <b>одна строка = один аккаунт</b>.\n\n"
        "Формат:\n"
        "<code>session_string|+62851...|Индонезия|Premium|api_id|api_hash</code>\n\n"
        "Только session_string — обязательно. Остальное опционально."
    )
    await c.answer()


@dp.message(TgStates.add_accounts)
async def msg_tg_add(m: Message, state: FSMContext):
    raw = [ln.strip() for ln in (m.text or "").splitlines() if ln.strip()]
    if not raw:
        await m.answer("Пусто, кидай ещё раз:")
        return
    added, skipped = 0, 0
    for ln in raw:
        parts = [p.strip() for p in ln.split("|")]
        sess = parts[0] if parts else ""
        phone = parts[1] if len(parts) > 1 else ""
        country = parts[2] if len(parts) > 2 else ""
        note = parts[3] if len(parts) > 3 else ""
        api_id = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        api_hash = parts[5] if len(parts) > 5 else ""
        if not sess:
            skipped += 1
            continue
        exists = await db_fetchone("SELECT id FROM tg_accounts WHERE session_str=?", (sess,))
        if exists:
            skipped += 1
            continue
        await db_exec(
            "INSERT INTO tg_accounts(session_str, phone, country, note, api_id, api_hash, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (sess, phone, country, note, api_id, api_hash, datetime.utcnow().isoformat())
        )
        added += 1
    await state.clear()
    rows = await db_fetchall("SELECT * FROM tg_accounts ORDER BY id DESC LIMIT 30")
    await m.answer(f"📥 Добавлено: {added}, пропущено: {skipped}.", reply_markup=tg_list_kb(rows))


@dp.callback_query(F.data.startswith("tg_card:"))
async def cb_tg_card(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    aid = int(c.data.split(":")[1])
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if not row:
        await c.answer("Не найден", show_alert=True)
        return
    await c.message.edit_text(await tg_card_text(row), reply_markup=tg_card_kb(aid))
    await c.answer()


@dp.callback_query(F.data.startswith("tg_get:"))
async def cb_tg_get(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    aid = int(c.data.split(":")[1])
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if not row:
        await c.answer("Не найден", show_alert=True)
        return
    await c.answer("Ищу код…")
    status = await bot.send_message(c.from_user.id, f"⏳ Ищу код для #{aid} ({row['country'] or '?'})…")
    api_id, api_hash = await resolve_api(row)
    code, err = await tg_wait_code(row["session_str"], time.time() - 300, api_id, api_hash,
                                   timeout=180, interval=3)
    if code:
        await status.edit_text(f"🔑 <b>Код входа</b> для #{aid}:\n<code>{code}</code>")
    else:
        await status.edit_text(f"❌ Код для #{aid} не получен: {err}")


@dp.callback_query(F.data.startswith("tg_last:"))
async def cb_tg_last(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if not row:
        await c.answer("Не найден", show_alert=True)
        return
    await c.answer("Читаю…")
    api_id, api_hash = await resolve_api(row)
    code, err = await tg_read_last_code(row["session_str"], api_id, api_hash)
    if code:
        await bot.send_message(c.from_user.id, f"📖 Последний код для #{aid}: <code>{code}</code>")
    else:
        await bot.send_message(c.from_user.id, f"📖 Для #{aid} кодов нет: {err}")


@dp.callback_query(F.data.startswith("tg_del:"))
async def cb_tg_del(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    await db_exec("DELETE FROM tg_accounts WHERE id=?", (aid,))
    await c.answer("Удалён")
    rows = await db_fetchall("SELECT * FROM tg_accounts ORDER BY id DESC LIMIT 30")
    await c.message.edit_text(f"👤 <b>Аккаунты TG</b> ({len(rows)}):", reply_markup=tg_list_kb(rows))


# ---------------- админ: API на аккаунт ----------------

@dp.callback_query(F.data.startswith("tg_api:"))
async def cb_tg_api(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if not row:
        await c.answer("Не найден", show_alert=True)
        return
    own_id = int(row["api_id"] or 0)
    own_hash = row["api_hash"] or ""
    text = (
        f"⚙️ <b>API для аккаунта #{aid}</b>\n\n"
        f"Свой API ID: <code>{own_id or '—'}</code>\n"
        f"Свой API Hash: <code>{mask(own_hash)}</code>\n\n"
        "Если пусто — используется глобальный."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ API ID", callback_data=f"tg_apiid:{aid}"),
         InlineKeyboardButton(text="✏️ API Hash", callback_data=f"tg_apihash:{aid}")],
        [InlineKeyboardButton(text="♻️ Сбросить", callback_data=f"tg_apireset:{aid}")],
        [InlineKeyboardButton(text="⬅️ К аккаунту", callback_data=f"tg_card:{aid}")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("tg_apiid:"))
async def cb_tg_apiid(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    await state.update_data(tg_aid=aid)
    await state.set_state(TgStates.set_api_id)
    await c.message.edit_text("Введи API ID (число). «0» — сбросить:")
    await c.answer()


@dp.callback_query(F.data.startswith("tg_apihash:"))
async def cb_tg_apihash(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    await state.update_data(tg_aid=aid)
    await state.set_state(TgStates.set_api_hash)
    await c.message.edit_text("Введи API Hash. «-» — сбросить:")
    await c.answer()


@dp.message(TgStates.set_api_id)
async def msg_tg_apiid(m: Message, state: FSMContext):
    data = await state.get_data()
    aid = data.get("tg_aid")
    txt = (m.text or "").strip()
    if not txt.isdigit():
        await m.answer("Нужно число. Ещё раз:")
        return
    val = int(txt)
    await db_exec("UPDATE tg_accounts SET api_id=? WHERE id=?", (val if val > 0 else 0, aid))
    await state.clear()
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if row:
        await m.answer(await tg_card_text(row), reply_markup=tg_card_kb(aid))


@dp.message(TgStates.set_api_hash)
async def msg_tg_apihash(m: Message, state: FSMContext):
    data = await state.get_data()
    aid = data.get("tg_aid")
    txt = (m.text or "").strip()
    if txt in ("-", "0"):
        val = ""
    else:
        if len(txt) < 16:
            await m.answer("Слишком короткий hash. Ещё раз:")
            return
        val = txt
    await db_exec("UPDATE tg_accounts SET api_hash=? WHERE id=?", (val, aid))
    await state.clear()
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if row:
        await m.answer(await tg_card_text(row), reply_markup=tg_card_kb(aid))


@dp.callback_query(F.data.startswith("tg_apireset:"))
async def cb_tg_apireset(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    aid = int(c.data.split(":")[1])
    await db_exec("UPDATE tg_accounts SET api_id=0, api_hash='' WHERE id=?", (aid,))
    row = await db_fetchone("SELECT * FROM tg_accounts WHERE id=?", (aid,))
    if row:
        await c.message.edit_text(await tg_card_text(row), reply_markup=tg_card_kb(aid))
    await c.answer("Сброшено")


# ---------------- админ: глобальные API ----------------

async def adm_api_text() -> str:
    gid = await get_setting("tg_api_id", "")
    ghash = await get_setting("tg_api_hash", "")
    eff_id, eff_hash = await resolve_api(None)
    return (
        "⚙️ <b>API ID / API Hash (глобальные)</b>\n\n"
        f"Из панели: id=<code>{gid or '—'}</code>, hash=<code>{mask(ghash)}</code>\n"
        f"Эффективные: id=<code>{eff_id}</code>, hash=<code>{mask(eff_hash)}</code>\n\n"
        "Приоритет: свой у аккаунта → глобальный → env/десктопный fallback.\n"
        "Свои: my.telegram.org → API development tools."
    )


def adm_api_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ API ID", callback_data="adm_api_id"),
         InlineKeyboardButton(text="✏️ API Hash", callback_data="adm_api_hash")],
        [InlineKeyboardButton(text="♻️ Сбросить к env", callback_data="adm_api_reset")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_main")]
    ])


@dp.callback_query(F.data == "adm_api")
async def cb_adm_api(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    await c.message.edit_text(await adm_api_text(), reply_markup=adm_api_kb())
    await c.answer()


@dp.callback_query(F.data == "adm_api_id")
async def cb_adm_api_id(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.set_state(ApiStates.set_id)
    await c.message.edit_text("Введи глобальный API ID (число):")
    await c.answer()


@dp.callback_query(F.data == "adm_api_hash")
async def cb_adm_api_hash(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.set_state(ApiStates.set_hash)
    await c.message.edit_text("Введи глобальный API Hash:")
    await c.answer()


@dp.message(ApiStates.set_id)
async def msg_api_id(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if not txt.isdigit() or int(txt) <= 0:
        await m.answer("Нужно положительное число. Ещё раз:")
        return
    await set_setting("tg_api_id", str(int(txt)))
    await state.clear()
    await m.answer("✅ Глобальный API ID сохранён.", reply_markup=admin_kb())


@dp.message(ApiStates.set_hash)
async def msg_api_hash(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if len(txt) < 16:
        await m.answer("Слишком короткий hash. Ещё раз:")
        return
    await set_setting("tg_api_hash", txt)
    await state.clear()
    await m.answer("✅ Глобальный API Hash сохранён.", reply_markup=admin_kb())


@dp.callback_query(F.data == "adm_api_reset")
async def cb_adm_api_reset(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return
    await db_exec("DELETE FROM settings WHERE key IN ('tg_api_id','tg_api_hash')")
    await c.message.edit_text(await adm_api_text(), reply_markup=adm_api_kb())
    await c.answer("Сброшено к env")


# ---------------- optional health for Render ----------------

async def maybe_start_health():
    port = os.getenv("PORT", "").strip()
    if not port:
        return None
    from aiohttp import web

    async def handle_health(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port))
    await site.start()
    logging.info("health on :%s", port)
    return runner


# ---------------- main ----------------

async def set_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="Меню"),
        BotCommand(command="admin", description="Админка"),
    ])
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as e:
        logging.warning("menu button: %s", e)


async def main():
    await init_db()
    await maybe_start_health()
    await set_commands()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
