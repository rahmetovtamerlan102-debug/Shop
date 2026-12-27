# language: Python, file: bot.py
# Магазин аккаунтов: PostgreSQL (asyncpg), цены в ⭐, оплата Stars + баланс + Crypto Pay.
# Env: BOT_TOKEN, ADMIN_IDS, DATABASE_URL, TG_API_ID, TG_API_HASH, CRYPTO_PAY_TOKEN, PUBLIC_URL

import asyncio
import hashlib
import hmac
import html
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
load_dotenv()

import aiohttp
from aiohttp import web
import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BotCommand, MenuButtonCommands, LabeledPrice, PreCheckoutQuery,
    CopyTextButton, WebAppInfo
)
from telethon import TelegramClient
from telethon.sessions import StringSession

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN пуст — заполни env")

BASE_ADMIN_IDS = [383986132, 5021557806]
_env_admins = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]
ADMIN_IDS = list(dict.fromkeys(_env_admins + BASE_ADMIN_IDS))

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise SystemExit("DATABASE_URL пуст — нужна строка postgres://user:pass@host:5432/db")

TG_API_ID = int(os.getenv("TG_API_ID", "2040"))
TG_API_HASH = os.getenv("TG_API_HASH", "b18441a1ff607e10a989891a5462e627")

TG_SERVICE_ID = 777000
_CODE_RE = re.compile(r"\b(\d{5})\b")
_CODE_LOOSE = re.compile(r"\b(\d{4,6})\b")

QUICK_TOPUPS = [50, 100, 200, 500, 1000]
SUPPORT_CONTACT = "@bogznoza"

PUBLIC_URL = os.getenv("PUBLIC_URL", "https://shop-94i6.onrender.com").rstrip("/")
WEBHOOK_URL = f"{PUBLIC_URL}/crypto-webhook"

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
CRYPTO_PAY_API = "https://pay.crypt.bot/api"
RUB_PER_USD = 50.0  # 5 ₽ = $0.1

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

BLUE_STYLE = "primary"
GREEN_STYLE = "success"
RED_STYLE = "danger"
CATALOG_STYLE = "primary"
ACCS_STYLE = "success"
ORDERS_STYLE = "primary"
PROFILE_STYLE = "danger"


def _btn(text: str, data: str | None = None, style: str | None = None,
         url: str | None = None) -> InlineKeyboardButton:
    payload = {"text": text}
    if data is not None:
        payload["callback_data"] = data
    if url is not None:
        payload["url"] = url
    if style:
        payload["style"] = style
    try:
        return InlineKeyboardButton.model_validate(payload)
    except Exception:
        payload.pop("style", None)
        return InlineKeyboardButton.model_validate(payload)


def _copy_btn(label: str, value: str) -> InlineKeyboardButton:
    try:
        return InlineKeyboardButton(
            text=label, copy_text=CopyTextButton(text=value[:256])
        )
    except Exception:
        return InlineKeyboardButton(text=label, callback_data="noop")


def _back(data: str, label: str = "⬅️ Назад") -> InlineKeyboardButton:
    return _btn(label, data, style=BLUE_STYLE)


def _webapp_btn(label: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, web_app=WebAppInfo(url=url))


def stars_for(price) -> int:
    return max(1, int(round(float(price))))


def rub_to_usd(rub) -> float:
    return round(float(rub) / RUB_PER_USD, 2)


def is_alive(row) -> int:
    if row is None:
        return 0
    try:
        val = row["session_alive"]
    except Exception:
        return 1
    if val is None:
        return 1
    return 1 if int(val) else 0


def _is_new(p) -> bool:
    try:
        created = p["created_at"]
        if created is None:
            return False
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).days < 3
    except Exception:
        return False


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _fit_label(head: str, name: str, tail: str, limit: int = 64) -> str:
    full = f"{head} · {name} · {tail}"
    if _utf16_len(full) <= limit:
        return full
    room = limit - _utf16_len(head) - _utf16_len(tail) - 6
    if room < 1:
        return f"{head} · {tail}"[:limit]
    cut = ""
    for ch in name:
        if _utf16_len(cut + ch) > room:
            break
        cut += ch
    if cut != name:
        cut = cut.rstrip() + "…"
    return f"{head} · {cut} · {tail}"


def _product_button_label(p, prefix: str = "") -> str:
    name = (p["name"] or "").strip() or "Товар"
    stock = int(p["stock"] or 0)
    sb = int(p["has_spamblock"] or 0)
    otleg = (p["otleg"] or "").strip()
    price = f"{stars_for(p['price'])} ⭐"

    head = f"{prefix}{name}"

    parts = [head, f"{stock} шт"]
    if sb:
        parts.append("⚠️")
    if otleg:
        parts.append(f"⏳ {otleg}")
    parts.append(price)

    def join(ps):
        return " · ".join(ps)

    label = join(parts)
    if len(label) <= 64:
        return label

    if otleg:
        parts = [head, f"{stock} шт"]
        if sb:
            parts.append("⚠️")
        parts.append(price)
        label = join(parts)
        if len(label) <= 64:
            return label

    if sb:
        parts = [head, f"{stock} шт", price]
        label = join(parts)
        if len(label) <= 64:
            return label

    fixed = " · ".join([f"{stock} шт", price])
    room = 64 - len(fixed) - 3
    if room < 1:
        return (head + " · " + fixed)[:64]
    short = name[:room].rstrip()
    if len(name) > room:
        short = short[:room - 1].rstrip() + "…"
    return f"{prefix}{short} · {fixed}"


# ---------------- PostgreSQL ----------------

_pool: asyncpg.Pool | None = None


def _pg(sql: str) -> str:
    out = []
    n = 0
    for ch in sql:
        if ch == "?":
            n += 1
            out.append(f"${n}")
        else:
            out.append(ch)
    return "".join(out)


async def init_pool():
    global _pool
    _pool = await asyncpg.create_pool(
        DATABASE_URL, min_size=1, max_size=10, command_timeout=30
    )
    logging.info("pg pool ready")


async def init_db():
    async with _pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            category_id INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            price DOUBLE PRECISION NOT NULL,
            stock INTEGER DEFAULT 0,
            has_spamblock INTEGER DEFAULT 0,
            otleg TEXT DEFAULT '',
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """)
        await conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()")
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_items (
            id SERIAL PRIMARY KEY,
            product_id INTEGER NOT NULL,
            session_str TEXT NOT NULL,
            phone TEXT DEFAULT '',
            password_2fa TEXT DEFAULT '',
            label TEXT DEFAULT '',
            sold INTEGER DEFAULT 0,
            session_alive INTEGER DEFAULT 1
        )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_stock_product ON stock_items(product_id, sold)")
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            status TEXT DEFAULT 'awaiting_payment',
            total DOUBLE PRECISION NOT NULL,
            created_at TEXT NOT NULL
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS order_items (
            id SERIAL PRIMARY KEY,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price DOUBLE PRECISION NOT NULL
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS order_bundles (
            id SERIAL PRIMARY KEY,
            order_id INTEGER NOT NULL,
            stock_id INTEGER NOT NULL
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS tg_accounts (
            id SERIAL PRIMARY KEY,
            session_str TEXT NOT NULL UNIQUE,
            phone TEXT DEFAULT '',
            country TEXT DEFAULT '',
            note TEXT DEFAULT '',
            api_id INTEGER DEFAULT 0,
            api_hash TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT DEFAULT ''
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            balance BIGINT DEFAULT 0,
            created_at TEXT DEFAULT ''
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS catalog_subs (
            user_id BIGINT PRIMARY KEY,
            created_at TEXT DEFAULT ''
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            charge_id TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            amount INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref_id INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """)
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_events (
            id SERIAL PRIMARY KEY,
            provider TEXT NOT NULL,
            event_id TEXT NOT NULL,
            processed_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(provider, event_id)
        )
        """)
        await conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS charge_id TEXT")
        await conn.execute("ALTER TABLE stock_items ADD COLUMN IF NOT EXISTS reserved_until TIMESTAMPTZ")
        await conn.execute("ALTER TABLE stock_items ADD COLUMN IF NOT EXISTS order_id INTEGER")
        await conn.execute("ALTER TABLE payments ADD COLUMN IF NOT EXISTS processed INTEGER DEFAULT 0")
    logging.info("db ready")


async def db_fetchall(query, params=()):
    async with _pool.acquire() as conn:
        return await conn.fetch(_pg(query), *params)


async def db_fetchone(query, params=()):
    async with _pool.acquire() as conn:
        return await conn.fetchrow(_pg(query), *params)


async def db_exec(query, params=()):
    async with _pool.acquire() as conn:
        await conn.execute(_pg(query), *params)


# ---------------- баланс ----------------

async def get_balance(uid: int) -> int:
    row = await db_fetchone("SELECT balance FROM users WHERE user_id=?", (uid,))
    return int(row["balance"]) if row else 0


async def add_balance(uid: int, amount: int) -> int:
    await db_exec(
        "INSERT INTO users(user_id, balance, created_at) VALUES (?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET balance = users.balance + EXCLUDED.balance",
        (uid, int(amount), datetime.utcnow().isoformat())
    )
    return await get_balance(uid)


async def deduct_balance(uid: int, amount: int) -> bool:
    async with _pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT balance FROM users WHERE user_id=$1 FOR UPDATE", uid
            )
            if not row or int(row["balance"]) < int(amount):
                return False
            await conn.execute(
                "UPDATE users SET balance = balance - $1 WHERE user_id=$2",
                int(amount), uid
            )
            return True


async def _safe_send(uid: int, text: str, kb=None) -> bool:
    try:
        await bot.send_message(uid, text, reply_markup=kb)
        return True
    except Exception as e:
        logging.warning("send to %s failed: %s", uid, e)
        return False


async def process_topup_payment(charge_id: str, uid: int, amount: int) -> bool:
    try:
        async with _pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO payments(charge_id, user_id, amount, kind) "
                    "VALUES ($1,$2,$3,'topup')",
                    charge_id, uid, amount
                )
                await conn.execute(
                    "INSERT INTO users(user_id, balance, created_at) VALUES ($1,$2,$3) "
                    "ON CONFLICT(user_id) DO UPDATE SET balance = users.balance + EXCLUDED.balance",
                    uid, amount, datetime.utcnow().isoformat()
                )
        return True
    except asyncpg.UniqueViolationError:
        return False


async def process_order_payment(charge_id: str, uid: int, amount: int, oid: int) -> str:
    try:
        async with _pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO payments(charge_id, user_id, amount, kind, ref_id) "
                "VALUES ($1,$2,$3,'order',$4)",
                charge_id, uid, amount, oid
            )
        return "new"
    except asyncpg.UniqueViolationError:
        return "dup"


async def create_reserved_order(uid: int, pid: int, price: float, name: str):
    async with _pool.acquire() as conn:
        async with conn.transaction():
            item = await conn.fetchrow(
                "SELECT id FROM stock_items WHERE product_id=$1 AND sold=0 "
                "AND (reserved_until IS NULL OR reserved_until < NOW()) "
                "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
                pid
            )
            if not item:
                return False, "Нет в наличии", None
            oid = await conn.fetchval(
                "INSERT INTO orders(user_id, status, total, created_at) "
                "VALUES ($1,'awaiting_payment',$2,$3) RETURNING id",
                uid, price, datetime.utcnow().isoformat()
            )
            await conn.execute(
                "INSERT INTO order_items(order_id, product_id, name, quantity, price) "
                "VALUES ($1,$2,$3,1,$4)",
                oid, pid, name, price
            )
            await conn.execute(
                "UPDATE stock_items SET reserved_until = NOW() + INTERVAL '15 minutes', "
                "order_id = $1 WHERE id = $2",
                oid, item["id"]
            )
            return True, None, oid


async def cleanup_reservations():
    while True:
        try:
            await db_exec(
                "UPDATE stock_items SET reserved_until=NULL, order_id=NULL "
                "WHERE sold=0 AND reserved_until IS NOT NULL AND reserved_until < NOW()"
            )
            cutoff = (datetime.utcnow() - timedelta(minutes=15)).isoformat()
            await db_exec(
                "UPDATE orders SET status='cancelled' "
                "WHERE status='awaiting_payment' AND created_at < ?",
                (cutoff,)
            )
        except Exception as e:
            logging.warning("cleanup: %s", e)
        await asyncio.sleep(60)


# ---------------- settings + API ----------------

async def get_setting(key: str, default: str = "") -> str:
    row = await db_fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


async def set_setting(key: str, value: str):
    await db_exec(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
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


# ---------------- Crypto Pay ----------------

def verify_crypto_signature(body: bytes, signature: str) -> bool:
    if not signature or not CRYPTO_PAY_TOKEN:
        return False
    expected = hmac.new(
        CRYPTO_PAY_TOKEN.encode(),
        body,
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


async def crypto_create_invoice(amount_rub: float, uid: int, payload: str) -> dict:
    if not CRYPTO_PAY_TOKEN:
        return {"ok": False, "error": "CRYPTO_PAY_TOKEN не задан"}
    usd = rub_to_usd(amount_rub)
    headers = {"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}
    data = {
        "currency_type": "fiat",
        "fiat": "RUB",
        "amount": f"{int(round(amount_rub))}",
        "accepted_assets": "TON,USDT",
        "description": f"Пополнение на {int(amount_rub)} ₽ (${usd:.2f})",
        "payload": payload,
        "expires_in": 3600,
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{CRYPTO_PAY_API}/createInvoice", json=data, headers=headers
        ) as resp:
            return await resp.json()


async def crypto_get_invoice(invoice_id: int) -> dict:
    headers = {"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}
    params = {"invoice_ids": str(invoice_id)}
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{CRYPTO_PAY_API}/getInvoices", params=params, headers=headers
        ) as resp:
            return await resp.json()


async def poll_crypto_invoice(invoice_id: int, uid: int, amount: int):
    for _ in range(120):
        await asyncio.sleep(5)
        res = await crypto_get_invoice(invoice_id)
        if not res.get("ok") or not res.get("result"):
            continue
        inv = res["result"][0]
        if inv["status"] == "paid":
            row = await db_fetchone(
                "SELECT processed FROM payments WHERE charge_id=? AND kind='crypto_topup'",
                (str(invoice_id),)
            )
            if row and int(row["processed"]) == 0:
                await add_balance(uid, amount)
                await db_exec(
                    "UPDATE payments SET processed=1 WHERE charge_id=?",
                    (str(invoice_id),)
                )
                await _safe_send(
                    uid,
                    f"✅ Баланс пополнен на <b>{amount} ₽</b> через Crypto.",
                    await main_kb(uid)
                )
            break


async def handle_crypto_webhook(request: web.Request):
    body = await request.read()
    signature = request.headers.get("crypto-pay-api-signature", "")

    if not verify_crypto_signature(body, signature):
        return web.Response(status=403, text="bad signature")

    try:
        data = await request.json()
    except Exception:
        return web.Response(status=400, text="bad json")

    if data.get("update_type") != "invoice_paid":
        return web.Response(text="ok")

    inv = data.get("payload") or {}
    invoice_id = inv.get("invoice_id")
    payload = inv.get("payload", "")

    if not invoice_id or not payload.startswith("topup:"):
        return web.Response(text="ok")

    try:
        _, uid_s, amount_s = payload.split(":")
        uid, amount = int(uid_s), int(amount_s)
    except Exception:
        return web.Response(text="ok")

    try:
        await db_exec(
            "INSERT INTO payment_events(provider, event_id) VALUES (?,?)",
            ("crypto", str(invoice_id))
        )
    except asyncpg.UniqueViolationError:
        return web.Response(text="ok")

    await add_balance(uid, amount)
    await _safe_send(
        uid,
        f"✅ Баланс пополнен на <b>{amount} ₽</b> через Crypto.",
        await main_kb(uid)
    )
    return web.Response(text="ok")


# ---------------- helpers ----------------

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def mask(s: str) -> str:
    if not s:
        return "—"
    if len(s) <= 10:
        return s
    return s[:6] + "…" + s[-4:]


WELCOME_TEXT = (
    "👋 <b>Добро пожаловать</b>\n\n"
    "<i>Готовые аккаунты — сразу после оплаты.</i>\n\n"
    "Выбери раздел ниже 👇"
)


async def main_kb(uid: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("🛒 Каталог", "catalog", style=CATALOG_STYLE)],
        [
            _btn("🗝 Аккаунты", "myaccs", style=ACCS_STYLE),
            _btn("💳 Пополнить", "topup", style=GREEN_STYLE),
        ],
        [
            _btn("🧾 Покупки", "my_orders", style=ORDERS_STYLE),
            _btn("👤 Профиль", "profile", style=PROFILE_STYLE),
        ],
        [_btn("❓ Поддержка", "help", style=RED_STYLE)],
    ])


async def admin_summary() -> str:
    prods = await db_fetchone("SELECT COUNT(*) AS n FROM products")
    stock = await db_fetchone("SELECT COALESCE(SUM(stock),0) AS n FROM products")
    orders = await db_fetchone("SELECT COUNT(*) AS n FROM orders")
    paid = await db_fetchone("SELECT COUNT(*) AS n FROM orders WHERE status='paid'")
    users = await db_fetchone("SELECT COUNT(*) AS n FROM users")
    bal = await db_fetchone("SELECT COALESCE(SUM(balance),0) AS n FROM users")
    return (
        "🔧 <b>Админ-панель</b>\n\n"
        "📊 <b>Сводка</b>\n"
        f"🛍 Товаров: <b>{prods['n']}</b>\n"
        f"📦 В наличии: <b>{stock['n']}</b>\n"
        f"🧾 Заказов: <b>{orders['n']}</b> · оплачено: <b>{paid['n']}</b>\n"
        f"👥 Юзеров: <b>{users['n']}</b> · балансов: <b>{bal['n']} ₽</b>\n\n"
        "Выбери раздел 👇"
    )


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="adm_add_acc")],
        [
            InlineKeyboardButton(text="📦 Товары", callback_data="adm_products"),
            InlineKeyboardButton(text="🧾 Заказы", callback_data="adm_orders"),
        ],
        [InlineKeyboardButton(text="💸 Возврат по заказу", callback_data="adm_refund")],
        [
            InlineKeyboardButton(text="👤 Аккаунты TG", callback_data="adm_tg"),
            InlineKeyboardButton(text="⚙️ API", callback_data="adm_api"),
        ],
        [_back("back_main")],
    ])


def extract_code(text: str) -> str | None:
    if not text:
        return None
    m = _CODE_RE.search(text) or _CODE_LOOSE.search(text)
    return m.group(1) if m else None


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
            "INSERT INTO stock_items(product_id, session_str, phone, password_2fa, label, session_alive) "
            "VALUES (?,?,?,?,?,1)",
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


def product_details_block(p) -> str:
    parts = []
    desc = (p["description"] or "").strip()
    if desc:
        parts.append(
            "📝 <b>Описание</b>\n"
            f"<blockquote>{html.escape(desc)}</blockquote>"
        )
    sb = int(p["has_spamblock"] or 0)
    parts.append("🛡 Спамблок: <b>⚠️ Есть</b>" if sb else "🛡 Спамблок: <b>✅ Нет</b>")
    otleg = (p["otleg"] or "").strip()
    if otleg:
        parts.append(f"⏳ Отлёг: <b>{html.escape(otleg)}</b>")
    return "\n".join(parts)


async def _fulfill_order(oid: int):
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        return False, "Заказ не найден"
    if order["status"] == "paid":
        return False, "Уже обработан"
    if order["status"] in ("rejected", "cancelled"):
        return False, "Заказ отменён"

    items = await db_fetchall("SELECT * FROM order_items WHERE order_id=?", (oid,))

    for it in items:
        have = await db_fetchone(
            "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0 "
            "AND (order_id=? OR order_id IS NULL OR reserved_until < NOW())",
            (it["product_id"], oid)
        )
        if int(have["n"]) < int(it["quantity"]):
            return False, (
                f"Не хватает стока: {it['name']} нужно {it['quantity']}, "
                f"есть {have['n']}"
            )

    delivered = []
    async with _pool.acquire() as conn:
        async with conn.transaction():
            for it in items:
                rows = await conn.fetch(
                    "SELECT * FROM stock_items WHERE product_id=$1 AND sold=0 "
                    "AND (order_id=$2 OR order_id IS NULL OR reserved_until < NOW()) "
                    "ORDER BY CASE WHEN order_id=$2 THEN 0 ELSE 1 END, id "
                    "LIMIT $3 FOR UPDATE SKIP LOCKED",
                    it["product_id"], oid, it["quantity"]
                )
                if len(rows) < int(it["quantity"]):
                    raise RuntimeError(
                        f"Не хватает стока: {it['name']} нужно {it['quantity']}, есть {len(rows)}"
                    )
                for row in rows:
                    await conn.execute(
                        "UPDATE stock_items SET sold=1, reserved_until=NULL, order_id=NULL "
                        "WHERE id=$1", row["id"]
                    )
                    await conn.execute(
                        "INSERT INTO order_bundles(order_id, stock_id) VALUES ($1,$2)",
                        oid, row["id"]
                    )
                    delivered.append(row)
                await conn.execute(
                    "UPDATE products SET stock = GREATEST(stock - $1, 0) WHERE id=$2",
                    it["quantity"], it["product_id"]
                )
            await conn.execute("UPDATE orders SET status='paid' WHERE id=$1", oid)

    await _safe_send(
        order["user_id"],
        f"✅ Оплата по заказу #{oid} получена. Данные для входа:"
    )

    for row in delivered:
        lines = [
            "📱 <b>Данные для входа</b>",
            "",
            f"Номер: <code>{row['phone'] or '—'}</code>",
        ]
        if row["password_2fa"]:
            lines.append(f"Пароль 2FA: <code>{row['password_2fa']}</code>")
        lines.append("")
        lines.append("Введи номер на сервисе. Когда придёт код — нажми кнопку ниже.")
        kb_rows = []
        if row["phone"]:
            kb_rows.append([_copy_btn("📋 Копировать номер", row["phone"])])
        if row["password_2fa"]:
            kb_rows.append([_copy_btn("🔐 Копировать 2FA", row["password_2fa"])])
        kb_rows.append([InlineKeyboardButton(
            text="🔑 Получить код входа",
            callback_data=f"getcode:{oid}:{row['id']}"
        )])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
        await _safe_send(order["user_id"], "\n".join(lines), kb)

    return True, None


async def _send_stars_invoice(chat_id: int, oid: int, uid: int):
    order = await db_fetchone("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, uid))
    if not order:
        return False, "Заказ не найден"
    if order["status"] == "paid":
        return False, "Заказ уже оплачен"
    if order["status"] in ("rejected", "cancelled"):
        return False, "Заказ отклонён или отменён"
    if order["status"] != "awaiting_payment":
        return False, "Заказ уже обработан"

    items = await db_fetchall("SELECT name, quantity FROM order_items WHERE order_id=?", (oid,))
    stars = stars_for(order["total"])
    title = f"Заказ #{oid}"
    desc = " | ".join(f"{it['name']} ×{it['quantity']}" for it in items) or "Аккаунт Telegram"
    desc = desc[:250]
    try:
        await bot.send_invoice(
            chat_id=chat_id,
            title=title[:32],
            description=desc,
            payload=f"order:{oid}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"Заказ #{oid}", amount=stars)],
        )
        return True, None
    except Exception as e:
        logging.exception("send_invoice")
        return False, str(e)


# ---------------- Stars ----------------

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    payload = q.invoice_payload or ""
    if payload.startswith("topup:"):
        try:
            amount = int(payload.split(":", 1)[1])
        except Exception:
            await q.answer(ok=False, error_message="Некорректная сумма")
            return
        if int(q.total_amount) != amount:
            await q.answer(ok=False, error_message="Сумма не совпадает")
            return
        await q.answer(ok=True)
        return

    if not payload.startswith("order:"):
        await q.answer(ok=False, error_message="Неизвестный платёж")
        return
    try:
        oid = int(payload.split(":", 1)[1])
    except Exception:
        await q.answer(ok=False, error_message="Некорректный заказ")
        return

    order = await db_fetchone(
        "SELECT * FROM orders WHERE id=? AND user_id=?", (oid, q.from_user.id)
    )
    if not order:
        await q.answer(ok=False, error_message="Заказ не найден")
        return
    if order["status"] != "awaiting_payment":
        await q.answer(ok=False, error_message="Заказ уже обработан или отменён")
        return

    expected = stars_for(order["total"])
    if int(q.total_amount) != expected:
        await q.answer(ok=False, error_message="Сумма не совпадает")
        return

    items = await db_fetchall(
        "SELECT product_id, quantity FROM order_items WHERE order_id=?", (oid,)
    )
    for it in items:
        have = await db_fetchone(
            "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0 "
            "AND (order_id=? OR order_id IS NULL OR reserved_until < NOW())",
            (it["product_id"], oid)
        )
        if int(have["n"]) < int(it["quantity"]):
            await q.answer(ok=False, error_message="Товар распродан")
            return

    await q.answer(ok=True)


@dp.message(F.successful_payment)
async def msg_successful_payment(m: Message):
    sp = m.successful_payment
    if not sp or sp.currency != "XTR":
        return
    payload = sp.invoice_payload or ""
    charge_id = sp.telegram_payment_charge_id or ""
    if not charge_id:
        logging.error("successful_payment без charge_id, payload=%s", payload)
        return

    if payload.startswith("topup:"):
        try:
            amount = int(payload.split(":", 1)[1])
        except Exception:
            return
        if amount != int(sp.total_amount):
            return
        if not await process_topup_payment(charge_id, m.from_user.id, amount):
            logging.info("dup topup charge=%s uid=%s", charge_id, m.from_user.id)
            return
        bal = await get_balance(m.from_user.id)
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(
                    aid,
                    f"⭐ <b>Пополнение</b>\n"
                    f"Юзер <code>{m.from_user.id}</code>\n"
                    f"Сумма: <b>{amount} ₽</b>\n"
                    f"charge: <code>{charge_id}</code>"
                )
            except Exception:
                pass
        await m.answer(
            f"✅ Баланс пополнен на <b>{amount} ₽</b>.\n"
            f"Текущий баланс: <b>{bal} ₽</b>",
            reply_markup=await main_kb(m.from_user.id)
        )
        return

    if not payload.startswith("order:"):
        return
    try:
        oid = int(payload.split(":", 1)[1])
    except Exception:
        return

    order = await db_fetchone(
        "SELECT * FROM orders WHERE id=? AND user_id=?", (oid, m.from_user.id)
    )
    if not order:
        return
    if order["status"] == "paid":
        await m.answer("Заказ уже оплачен.")
        return

    res = await process_order_payment(charge_id, m.from_user.id, int(sp.total_amount), oid)
    if res == "dup":
        fresh = await db_fetchone("SELECT status FROM orders WHERE id=?", (oid,))
        if fresh and fresh["status"] == "paid":
            return
        logging.info("retry fulfill charge=%s order=%s", charge_id, oid)

    await db_exec("UPDATE orders SET charge_id=? WHERE id=?", (charge_id, oid))

    try:
        ok, err = await _fulfill_order(oid)
    except Exception as e:
        logging.exception("fulfill order %s", oid)
        ok, err = False, f"сбой выдачи: {e}"

    if not ok:
        await db_exec("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(
                    aid,
                    f"⚠️ Заказ #{oid} оплачен, но не выдан: {err}\n"
                    f"Юзер: <code>{order['user_id']}</code>\n"
                    f"charge: <code>{charge_id}</code>\n"
                    f"Сумма: <b>{sp.total_amount} ⭐</b>\n"
                    "Сделай возврат: refundStarPayment"
                )
            except Exception:
                pass
        await m.answer(
            f"❌ Оплата прошла, но выдать заказ не удалось: {err}\n"
            "Напиши в поддержку — вернём звёзды."
        )
        return

    items = await db_fetchall(
        "SELECT name, quantity, price FROM order_items WHERE order_id=?", (oid,)
    )
    lines = "\n".join(
        f"• {it['name']} ×{it['quantity']} — {it['price']*it['quantity']:.0f} ⭐"
        for it in items
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(
                aid,
                f"⭐ <b>Оплата звёздами</b>\n"
                f"Заказ #{oid}, юзер <code>{order['user_id']}</code>\n"
                f"Сумма: <b>{sp.total_amount} ⭐</b>\n"
                f"charge: <code>{charge_id}</code>\n\n{lines}\n\n"
                "✅ Данные выданы автоматически."
            )
        except Exception:
            pass

    await m.answer(
        f"✅ Оплата <b>{sp.total_amount} ⭐</b> получена.\n"
        "Данные для входа отправлены выше — введи номер на сервисе и жми «🔑 Получить код входа».",
        reply_markup=await main_kb(m.from_user.id)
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


async def tg_logout_session(session_str: str, api_id: int, api_hash: str):
    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False, "сессия уже неактивна"
        await client.log_out()
        return True, None
    except Exception as e:
        return False, f"ошибка: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def tg_logout_all(session_str: str, api_id: int, api_hash: str):
    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False, "сессия уже неактивна"
        try:
            from telethon.tl.functions.auth import ResetAuthorizationsRequest
            await client(ResetAuthorizationsRequest())
        except Exception as e:
            logging.warning("ResetAuthorizations: %s", e)
        try:
            await client.log_out()
        except Exception:
            pass
        return True, None
    except Exception as e:
        return False, f"ошибка: {e}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ---------------- «Мои аккаунты» ----------------

async def _user_accounts(uid: int):
    rows = await db_fetchall("""
        SELECT si.*, p.name AS prod_name, o.id AS order_id,
               o.created_at AS bought_at, o.total AS paid
        FROM order_bundles ob
        JOIN stock_items si ON si.id = ob.stock_id
        JOIN orders o ON o.id = ob.order_id
        JOIN products p ON p.id = si.product_id
        WHERE o.user_id = ? AND o.status = 'paid'
        ORDER BY ob.id DESC
    """, (uid,))
    seen = set()
    out = []
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    return out


async def _user_account(uid: int, sid: int):
    return await db_fetchone("""
        SELECT si.*, p.name AS prod_name, o.id AS order_id,
               o.created_at AS bought_at, o.total AS paid
        FROM order_bundles ob
        JOIN stock_items si ON si.id = ob.stock_id
        JOIN orders o ON o.id = ob.order_id
        JOIN products p ON p.id = si.product_id
        WHERE o.user_id = ? AND o.status = 'paid' AND si.id = ?
        LIMIT 1
    """, (uid, sid))


def _myacc_card(a):
    alive = is_alive(a)
    alive_line = "🟢 Активна" if alive else "🔴 Завершена"
    lines = [
        f"🗝 Аккаунты › <b>{html.escape(a['prod_name'] or 'Аккаунт')}</b>",
        "",
        f"Номер: <code>{html.escape(a['phone'] or '—')}</code>",
    ]
    if a["password_2fa"]:
        lines.append(f"Пароль 2FA: <code>{html.escape(a['password_2fa'])}</code>")
    bought = (a["bought_at"] or "")[:10] if "bought_at" in a.keys() else ""
    paid = stars_for(a["paid"]) if "paid" in a.keys() and a["paid"] else 0
    lines += [
        "",
        f"🧾 Заказ: <b>#{a['order_id']}</b>",
    ]
    if paid:
        lines.append(f"💵 Куплен за: <b>{paid} ⭐</b>")
    if bought:
        lines.append(f"📅 Дата: <b>{bought}</b>")
    lines.append(f"🤖 Сессия бота: {alive_line}")
    if not alive:
        lines.append("<i>Сессия бота завершена — код входа недоступен.</i>")

    sid = a["id"]
    kb_rows = []
    if a["phone"]:
        kb_rows.append([_copy_btn("📋 Копировать номер", a["phone"])])
    if a["password_2fa"]:
        kb_rows.append([_copy_btn("🔐 Копировать 2FA", a["password_2fa"])])
    if alive:
        kb_rows.append([InlineKeyboardButton(
            text="🔑 Получить код входа",
            callback_data=f"myacc_code:{sid}"
        )])
    kb_rows.append([_btn(
        "🚪 Завершить сессию (бот)",
        f"myacc_logout:{sid}",
        style=RED_STYLE
    )])
    kb_rows.append([_btn(
        "🚫 Завершить все сессии",
        f"myacc_logout_all:{sid}",
        style=RED_STYLE
    )])
    kb_rows.append([_back("myaccs")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


# ---------------- FSM ----------------

class AddAccStates(StatesGroup):
    name = State()
    desc = State()
    price = State()
    spamblock = State()
    otleg = State()
    stock = State()


class StockStates(StatesGroup):
    lines = State()


class TopupStates(StatesGroup):
    amount = State()


class TgStates(StatesGroup):
    add_accounts = State()
    set_api_id = State()
    set_api_hash = State()


class ApiStates(StatesGroup):
    set_id = State()
    set_hash = State()


class RefundStates(StatesGroup):
    order_id = State()


# ---------------- /start, /admin ----------------

@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(WELCOME_TEXT, reply_markup=await main_kb(m.from_user.id))


@dp.message(Command("admin"))
async def cmd_admin(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    await m.answer(await admin_summary(), reply_markup=admin_kb())


@dp.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "Отменено.",
        reply_markup=await main_kb(m.from_user.id)
    )


@dp.callback_query(F.data == "adm_main")
async def cb_adm_main(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await c.message.edit_text(await admin_summary(), reply_markup=admin_kb())
    await c.answer()


# ---------------- поддержка ----------------

@dp.callback_query(F.data == "help")
async def cb_help(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text = (
        "🆘 <b>Поддержка</b>\n\n"
        "<blockquote>"
        "📩 <b>Куда писать</b>\n"
        f"{html.escape(SUPPORT_CONTACT)}\n"
        "<i>Отвечаем в течение дня, обычно быстрее.</i>"
        "</blockquote>\n"
        "<blockquote>"
        "📋 <b>Что приложить</b>\n"
        "• номер заказа — <code>#123</code>\n"
        "• скриншот оплаты или чек\n"
        "• что именно не работает: код не пришёл, аккаунт разлогинен, заказ не выдался"
        "</blockquote>\n"
        "<blockquote>"
        "💸 <b>Возвраты</b>\n"
        "Оплата прошла, а данные не выданы — вернём звёзды на баланс или отправим обратно. "
        "Напиши в поддержку с номером заказа."
        "</blockquote>\n"
        "<blockquote expandable>"
        "❔ <b>Частые вопросы</b>\n"
        "• <b>Код не пришёл</b> — убедись, что ввод номера уже запущен, и жми «🔑 Получить код» ещё раз\n"
        "• <b>Аккаунт разлогинился</b> — статус станет 🔴, код прочитать нельзя\n"
        "• <b>Заказ в ожидании</b> — бронь живёт 15 минут, потом снимается"
        "</blockquote>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("📩 Написать в поддержку", url=f"https://t.me/{SUPPORT_CONTACT.lstrip('@')}")],
        [_back("back_main")],
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data == "back_main")
async def cb_back(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text(
        WELCOME_TEXT,
        reply_markup=await main_kb(c.from_user.id)
    )
    await c.answer()


@dp.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = c.from_user.id
    orders = await db_fetchall(
        "SELECT id, status, total, created_at FROM orders WHERE user_id=? ORDER BY id", (uid,)
    )
    paid = [o for o in orders if o["status"] == "paid"]
    spent_i = int(sum(float(o["total"]) for o in paid))
    first = orders[0]["created_at"][:10] if orders else "—"
    bal = await get_balance(uid)
    u = c.from_user
    name = html.escape((u.full_name or "").strip() or "—")
    uname = f"@{html.escape(u.username)}" if u.username else "—"

    text = (
        "👤 <b>Профиль</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📛 Имя: {name}\n"
        f"🔗 Юзернейм: {uname}\n\n"
        f"💳 Баланс: <b>{bal} ₽</b>\n\n"
        f"🧾 Покупок: <b>{len(paid)}</b>\n"
        f"💰 Потрачено: <b>{spent_i} ₽</b>\n"
        f"📅 С нами с: <b>{first}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("💳 Пополнить", "topup", style=GREEN_STYLE)],
        [_back("back_main")],
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


# ---------------- пополнение ----------------

@dp.callback_query(F.data == "topup")
async def cb_topup(c: CallbackQuery, state: FSMContext):
    await state.clear()
    bal = await get_balance(c.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("⭐ Звёздами Telegram", "topup_stars", style=BLUE_STYLE)],
        [_btn("💎 Crypto", "topup_crypto_menu", style=GREEN_STYLE)],
        [_back("back_main")],
    ])
    await c.message.edit_text(
        "💳 <b>Пополнить</b>\n\n"
        f"Баланс: <b>{bal} ₽</b>\n\n"
        "<i>1 ⭐ = 1 ₽. Выбери способ оплаты:</i>",
        reply_markup=kb
    )
    await c.answer()


@dp.callback_query(F.data == "topup_stars")
async def cb_topup_stars(c: CallbackQuery, state: FSMContext):
    await state.clear()
    bal = await get_balance(c.from_user.id)
    rows = []
    for i in range(0, len(QUICK_TOPUPS), 3):
        chunk = QUICK_TOPUPS[i:i + 3]
        rows.append([
            InlineKeyboardButton(
                text=f"{amt} ⭐", callback_data=f"topup_amt:{amt}"
            ) for amt in chunk
        ])
    rows.append([_btn("✏️ Своя сумма", "topup_custom")])
    rows.append([_back("topup")])
    await c.message.edit_text(
        "⭐ <b>Пополнение звёздами</b>\n\n"
        f"Баланс: <b>{bal} ₽</b>\n\n"
        "Выбери сумму — счёт придёт в чат, оплати звёздами Telegram:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data == "topup_crypto_menu")
async def cb_topup_crypto_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = []
    for i in range(0, len(QUICK_TOPUPS), 3):
        chunk = QUICK_TOPUPS[i:i + 3]
        rows.append([
            _btn(f"💎 {amt} ₽ · ${rub_to_usd(amt):.2f}", f"topup_crypto:{amt}")
            for amt in chunk
        ])
    rows.append([_back("topup")])
    await c.message.edit_text(
        "💎 <b>Пополнение Crypto</b>\n\n"
        "<i>1 ⭐ = 1 ₽ · $0.1 = 5 ₽\n"
        "Оплата в TON или USDT по курсу счёта.</i>\n\n"
        "Выбери сумму:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("topup_crypto:"))
async def cb_topup_crypto(c: CallbackQuery):
    amount = int(c.data.split(":")[1])
    uid = c.from_user.id
    res = await crypto_create_invoice(amount, uid, f"topup:{uid}:{amount}")
    if not res.get("ok"):
        await c.answer(f"Ошибка: {res.get('error', 'неизвестно')}", show_alert=True)
        return
    inv = res["result"]
    invoice_id = inv["invoice_id"]
    url = inv["bot_invoice_url"]
    await db_exec(
        "INSERT INTO payments(charge_id, user_id, amount, kind, processed) VALUES (?,?,?,?,0)",
        (str(invoice_id), uid, amount, "crypto_topup")
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("💎 Оплатить", url=url, style=GREEN_STYLE)],
        [_back("topup_crypto_menu")]
    ])
    await c.message.edit_text(
        f"Счёт на <b>{amount} ₽</b> (${rub_to_usd(amount):.2f}) создан.\n\n"
        "Нажми «Оплатить», оплати TON/USDT — баланс пополнится автоматически.",
        reply_markup=kb
    )
    await c.answer()
    asyncio.create_task(poll_crypto_invoice(invoice_id, uid, amount))


@dp.callback_query(F.data.startswith("topup_amt:"))
async def cb_topup_amt(c: CallbackQuery):
    amount = int(c.data.split(":")[1])
    try:
        await bot.send_invoice(
            chat_id=c.message.chat.id,
            title="Пополнение баланса",
            description=f"{amount} ₽ на баланс",
            payload=f"topup:{amount}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Пополнение", amount=amount)],
        )
    except Exception as e:
        await c.answer(f"Ошибка: {e}", show_alert=True)
        return
    await c.answer(f"Счёт на {amount} ⭐ отправлен")


@dp.callback_query(F.data == "topup_custom")
async def cb_topup_custom(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopupStates.amount)
    await c.message.edit_text(
        "✏️ <b>Своя сумма</b>\n\n"
        "Введи число от 1 до 10000 ₽:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_back("topup_stars")]
        ])
    )
    await c.answer()


@dp.message(TopupStates.amount)
async def msg_topup_amount(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if not txt.isdigit():
        await m.answer("Нужно целое число. Ещё раз:")
        return
    amount = int(txt)
    if amount < 1 or amount > 10000:
        await m.answer("От 1 до 10000 ₽. Ещё раз:")
        return
    await state.clear()
    try:
        await bot.send_invoice(
            chat_id=m.chat.id,
            title="Пополнение баланса",
            description=f"{amount} ₽ на баланс",
            payload=f"topup:{amount}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Пополнение баланса", amount=amount)],
        )
    except Exception as e:
        await m.answer(f"❌ Не удалось создать счёт: {e}")


# ---------------- «Мои аккаунты» ----------------

@dp.callback_query(F.data == "myaccs")
async def cb_myaccs(c: CallbackQuery):
    all_accs = await _user_accounts(c.from_user.id)
    accs = [a for a in all_accs if is_alive(a)]
    if not accs:
        await c.message.edit_text(
            "🗝 <b>Мои аккаунты</b>\n\n"
            "<blockquote>"
            "Активных аккаунтов нет.\n"
            "Купленные — в разделе «🧾 Покупки»."
            "</blockquote>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn("🛒 Каталог", "catalog", style=CATALOG_STYLE)],
                [_back("back_main")],
            ])
        )
        await c.answer()
        return
    rows = []
    for a in accs:
        phone = a["phone"] or f"#{a['id']}"
        label = f"🟢 {phone} · {a['prod_name']}"
        if len(label) > 64:
            label = label[:61] + "…"
        rows.append([_btn(label, f"myacc:{a['id']}", style=GREEN_STYLE)])
    rows.append([_back("back_main")])
    await c.message.edit_text(
        "🗝 <b>Мои аккаунты</b>\n\n"
        "<i>Купленные аккаунты. Код входа — по кнопке внутри.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("myacc:"))
async def cb_myacc_view(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    a = await _user_account(c.from_user.id, sid)
    if not a:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    text, kb = _myacc_card(a)
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("myacc_code:"))
async def cb_myacc_code(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    a = await _user_account(c.from_user.id, sid)
    if not a:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    if not is_alive(a):
        text, kb = _myacc_card(a)
        await c.message.edit_text(text, reply_markup=kb)
        await c.answer("Сессия бота завершена — код не прочитать", show_alert=True)
        return
    await _do_code_lookup(c.message.chat.id, a, c)
    await c.answer()


@dp.callback_query(F.data.startswith("myacc_logout:"))
async def cb_myacc_logout(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    a = await _user_account(c.from_user.id, sid)
    if not a:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    if not is_alive(a):
        text, kb = _myacc_card(a)
        await c.message.edit_text(text, reply_markup=kb)
        await c.answer("Сессия уже завершена", show_alert=True)
        return
    await c.answer("Завершаю сессию бота…")
    api_id, api_hash = await resolve_api(None)
    ok, err = await tg_logout_session(a["session_str"], api_id, api_hash)
    if ok or "уже неактивна" in (err or ""):
        await db_exec("UPDATE stock_items SET session_alive=0 WHERE id=?", (sid,))
        fresh = await _user_account(c.from_user.id, sid)
        text, kb = _myacc_card(fresh)
        await c.message.edit_text(text, reply_markup=kb)
    else:
        await c.message.answer(f"❌ Не удалось завершить сессию: {err}")


@dp.callback_query(F.data.startswith("myacc_logout_all:"))
async def cb_myacc_logout_all(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    a = await _user_account(c.from_user.id, sid)
    if not a:
        await c.answer("Аккаунт не найден", show_alert=True)
        return
    if not is_alive(a):
        text, kb = _myacc_card(a)
        await c.message.edit_text(text, reply_markup=kb)
        await c.answer("Все сессии уже завершены", show_alert=True)
        return
    await c.answer("Завершаю все сессии…")
    api_id, api_hash = await resolve_api(None)
    ok, err = await tg_logout_all(a["session_str"], api_id, api_hash)
    if ok or "уже неактивна" in (err or ""):
        await db_exec("UPDATE stock_items SET session_alive=0 WHERE id=?", (sid,))
        fresh = await _user_account(c.from_user.id, sid)
        text, kb = _myacc_card(fresh)
        await c.message.edit_text(text, reply_markup=kb)
    else:
        await c.message.answer(f"❌ Не удалось завершить все сессии: {err}")


# ---------------- каталог ----------------

@dp.callback_query(F.data == "catalog")
async def cb_catalog(c: CallbackQuery):
    prods = await db_fetchall(
        "SELECT id, name, description, price, stock, has_spamblock, otleg, created_at "
        "FROM products WHERE stock > 0 ORDER BY id"
    )
    if not prods:
        text = (
            "🛒 <b>Каталог</b>\n\n"
            "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n\n"
            "Пока пусто — товары скоро появятся.\n\n"
            "Нажми «🔔 Сообщить», и я напишу, как только что-то завезут."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="🔔 Сообщить о поступлении",
                callback_data="cat_notify"
            )],
            [_back("back_main")],
        ])
        await c.message.edit_text(text, reply_markup=kb)
        await c.answer()
        return
    rows = []
    for p in prods:
        prefix = "🆕 " if _is_new(p) else ""
        label = _product_button_label(p, prefix)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"prod:{p['id']}")])
    rows.append([_back("back_main")])
    await c.message.edit_text(
        "🛒 <b>Каталог</b>\n\n<i>Выбирай — оплата сразу, выдача мгновенная.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data == "cat_notify")
async def cb_cat_notify(c: CallbackQuery):
    await db_exec(
        "INSERT INTO catalog_subs(user_id, created_at) VALUES (?,?) "
        "ON CONFLICT(user_id) DO NOTHING",
        (c.from_user.id, datetime.utcnow().isoformat())
    )
    await c.answer("Сообщу, как появятся товары ✅")


@dp.callback_query(F.data.startswith("prod:"))
async def cb_product(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Товар не найден", show_alert=True)
        return

    if int(p["stock"] or 0) > 0:
        stars = stars_for(p["price"])
        prefix = "🆕 " if _is_new(p) else ""
        blocks = [
            f"🛒 Каталог › <b>{prefix}{html.escape(p['name'])}</b>",
            "",
            product_details_block(p),
            "",
            f"💵 Цена: <b>{stars} ⭐</b>",
            f"📦 В наличии: <b>{p['stock']}</b>",
        ]
        text = "\n".join(blocks)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"💳 Купить · {stars} ⭐",
                callback_data=f"buy:{pid}"
            )],
            [_back("catalog")]
        ])
    else:
        text = (
            f"🛒 Каталог › <b>{html.escape(p['name'])}</b>\n\n"
            "❌ Товар распродан."
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [_back("catalog")]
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
    stars = stars_for(price)
    ok, err, oid = await create_reserved_order(uid, pid, price, p["name"])
    if not ok:
        await c.answer(err or "Товар только что разобрали", show_alert=True)
        return

    bal = await get_balance(uid)
    blocks = [
        f"🧾 Заказ <b>#{oid}</b> создан.",
        "",
        f"🛍 <b>{html.escape(p['name'])}</b> ×1 — {stars} ⭐",
        "",
        product_details_block(p),
        "",
        f"Сумма: <b>{stars} ⭐</b>",
        f"💳 Баланс: <b>{bal} ₽</b>",
        "",
        "<i>Товар зарезервирован на 15 минут. Успей оплатить — иначе бронь снимется.</i>",
    ]
    text = "\n".join(blocks)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"⭐ Оплатить · {stars} ⭐", f"stars:{oid}")],
        [_btn(f"💰 С баланса · {stars} ⭐", f"paybal:{oid}", style=GREEN_STYLE)],
        [InlineKeyboardButton(text="💳 Пополнить", callback_data="topup")],
        [_back("back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery):
    await c.answer()


@dp.callback_query(F.data.startswith("stars:"))
async def cb_stars_pay(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    ok, err = await _send_stars_invoice(c.message.chat.id, oid, c.from_user.id)
    if not ok:
        await c.answer(err or "Не удалось создать счёт", show_alert=True)
        return
    await c.answer("Счёт отправлен — оплати звёздами")


@dp.callback_query(F.data.startswith("paybal:"))
async def cb_pay_balance(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    uid = c.from_user.id
    order = await db_fetchone("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, uid))
    if not order:
        await c.answer("Заказ не найден", show_alert=True)
        return
    if order["status"] != "awaiting_payment":
        await c.answer("Заказ уже обработан", show_alert=True)
        return

    stars = stars_for(order["total"])
    ok_deduct = await deduct_balance(uid, stars)
    if not ok_deduct:
        bal = await get_balance(uid)
        await c.answer(
            f"Недостаточно: нужно {stars} ⭐, у тебя {bal} ₽", show_alert=True
        )
        return

    try:
        ok, err = await _fulfill_order(oid)
    except Exception as e:
        logging.exception("fulfill (balance) order %s", oid)
        ok, err = False, f"сбой выдачи: {e}"

    if not ok:
        await add_balance(uid, stars)
        await db_exec("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
        await c.answer(
            f"Не удалось выдать: {err}. Звёзды возвращены на баланс.",
            show_alert=True
        )
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(
                    aid,
                    f"⚠️ Заказ #{oid} (с баланса) не выдан: {err}\n"
                    f"Юзер: <code>{uid}</code>\n"
                    f"Сумма возвращена: <b>{stars} ₽</b>"
                )
            except Exception:
                pass
        return

    bal = await get_balance(uid)
    await c.answer(f"Оплачено с баланса. Остаток: {bal} ₽")
    await c.message.edit_text(
        f"✅ Заказ #{oid} оплачен с баланса ({stars} ⭐).\n"
        f"Остаток: <b>{bal} ₽</b>\n\n"
        "Данные для входа отправлены выше.",
        reply_markup=await main_kb(uid)
    )


@dp.callback_query(F.data.startswith("paid:"))
async def cb_paid_legacy(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    ok, err = await _send_stars_invoice(c.message.chat.id, oid, c.from_user.id)
    if not ok:
        await c.answer(err or "Не удалось создать счёт", show_alert=True)
        return
    await c.answer("Счёт отправлен — оплати звёздами")


# ---------------- покупки ----------------

@dp.callback_query(F.data == "my_orders")
async def cb_my_orders(c: CallbackQuery):
    orders = await db_fetchall(
        "SELECT id, status, total, created_at FROM orders "
        "WHERE user_id=? AND status IN ('paid','refunded') "
        "ORDER BY id DESC LIMIT 20",
        (c.from_user.id,)
    )
    if not orders:
        await c.message.edit_text(
            "🧾 <b>Покупки</b>\n\n"
            "<blockquote>Купленного пока нет — "
            "первая покупка появится здесь сразу после оплаты.</blockquote>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_btn("🛒 Каталог", "catalog", style=CATALOG_STYLE)],
                [_back("back_main")],
            ])
        )
        await c.answer()
        return

    oids = [o["id"] for o in orders]
    placeholders = ",".join(f"${i+1}" for i in range(len(oids)))
    items_rows = await db_fetchall(
        f"SELECT order_id, name, quantity, price FROM order_items "
        f"WHERE order_id IN ({placeholders}) ORDER BY id",
        tuple(oids)
    )
    by_order = {}
    for it in items_rows:
        by_order.setdefault(it["order_id"], []).append(it)

    rows = []
    for o in orders:
        items = by_order.get(o["id"], [])
        badge = "💸" if o["status"] == "refunded" else "✅"
        style = RED_STYLE if o["status"] == "refunded" else GREEN_STYLE
        name = items[0]["name"] if items else "Заказ"
        if len(items) > 1:
            name += f" +{len(items) - 1}"
        head = f"{badge} #{o['id']}"
        tail = f"{stars_for(o['total'])} ⭐"
        label = _fit_label(head, name, tail)
        rows.append([_btn(label, f"order:{o['id']}", style=style)])

    rows.append([_back("back_main")])

    await c.message.edit_text(
        "🧾 <b>Покупки</b>\n\n"
        "<i>Твоя история. Тап по сделке — и всё внутри.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("order:"))
async def cb_order_view(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    order = await db_fetchone(
        "SELECT * FROM orders WHERE id=? AND user_id=? "
        "AND status IN ('paid','refunded')",
        (oid, c.from_user.id)
    )
    if not order:
        await c.answer("Сделка не найдена", show_alert=True)
        return

    items = await db_fetchall(
        "SELECT name, quantity, price FROM order_items WHERE order_id=? ORDER BY id",
        (oid,)
    )

    st = order["status"]
    badge = "💸 возвращён" if st == "refunded" else "✅ оплачен"
    stars = stars_for(order["total"])
    when = (order["created_at"] or "")[:16].replace("T", " ")

    body_lines = []
    multi = len(items) > 1 or any(int(it["quantity"]) > 1 for it in items)
    for it in items:
        qty = int(it["quantity"])
        name = html.escape(it["name"])
        line = f"{name} ×{qty}" if qty > 1 else name
        if multi:
            line += f" — <b>{stars_for(it['price']) * qty} ⭐</b>"
        body_lines.append(line)
    if not body_lines:
        body_lines.append("<i>позиций нет</i>")

    card = (
        "<blockquote>"
        f"{badge}\n"
        + "\n".join(body_lines)
        + f"\n\n💵 Итого: <b>{stars} ⭐</b>"
        + (f"\n<i>📅 {when}</i>" if when else "")
        + "</blockquote>"
    )

    await c.message.edit_text(
        f"🧾 <b>Сделка #{oid}</b>\n\n{card}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_back("my_orders")]
        ])
    )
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
    if not is_alive(bundle):
        await bot.send_message(
            chat_id,
            "❌ Сессия бота для этого аккаунта завершена. Код входа прочитать нельзя."
        )
        return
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
        if err and "мёртвая" in err:
            await db_exec("UPDATE stock_items SET session_alive=0 WHERE id=?", (bundle["id"],))
            await status.edit_text(
                "❌ Сессия аккаунта разлогинена (неактивна).\n"
                "Статус обновлён на 🔴 Завершена."
            )
        else:
            await status.edit_text(
                f"❌ Код не получен: {err}\n"
                "Убедись, что ввод номера уже запущен, и нажми «🔑 Код» ещё раз."
            )


# ---------------- админ: добавление аккаунта ----------------

@dp.callback_query(F.data == "adm_add_acc")
async def cb_adm_add_acc(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await state.set_state(AddAccStates.name)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_back("adm_main")]
    ])
    await c.message.edit_text(
        "🔧 Админка › ➕ <b>Добавить аккаунт</b>\n\n"
        "<b>Шаг 1/6</b> — введи название товара.\n"
        "Например: <code>🇦🇲 Армения (+374) · ≈12.05.2025 (1 г. 7 мес.)</code>",
        reply_markup=kb
    )
    await c.answer()


@dp.message(AddAccStates.name)
async def msg_acc_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if not name:
        await m.answer("Пустое название. Ещё раз:")
        return
    await state.update_data(name=name)
    await state.set_state(AddAccStates.desc)
    await m.answer(
        f"✅ Название: <b>{html.escape(name)}</b>\n\n"
        "<b>Шаг 2/6</b> — описание товара.\n"
        "Покажется покупателю в блоке и в кнопке каталога.\n"
        "Если не нужно — отправь <code>-</code>"
    )


@dp.message(AddAccStates.desc)
async def msg_acc_desc(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    desc = "" if txt in ("-", "") else txt
    await state.update_data(desc=desc)
    await state.set_state(AddAccStates.price)
    await m.answer(
        "💵 <b>Шаг 3/6</b> — введи цену в рублях (целое число).\n"
        "Например: <code>100</code> ₽\n"
        "<i>1 ₽ = 1 ⭐ для покупателя</i>"
    )


@dp.message(AddAccStates.price)
async def msg_acc_price(m: Message, state: FSMContext):
    txt = (m.text or "").strip().replace(",", ".")
    try:
        price = int(round(float(txt)))
    except ValueError:
        await m.answer("Нужно целое число. Ещё раз:")
        return
    if price < 1:
        await m.answer("Минимум 1 ₽. Ещё раз:")
        return
    await state.update_data(price=price)
    await state.set_state(AddAccStates.spamblock)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Нет", callback_data="aa_sb:0"),
            InlineKeyboardButton(text="⚠️ Есть", callback_data="aa_sb:1"),
        ]
    ])
    await m.answer(
        f"💵 Цена: <b>{price} ₽</b>\n\n"
        "🛡 <b>Шаг 4/6</b> — есть ли спамблок?\n"
        "Выбери кнопку ниже:",
        reply_markup=kb
    )


@dp.callback_query(AddAccStates.spamblock, F.data.startswith("aa_sb:"))
async def cb_aa_sb(c: CallbackQuery, state: FSMContext):
    val = 1 if c.data.endswith(":1") else 0
    await state.update_data(has_spamblock=val)
    await state.set_state(AddAccStates.otleg)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ Пропустить", callback_data="aa_otleg_skip")]
    ])
    label = "⚠️ Есть" if val else "✅ Нет"
    await c.message.edit_text(
        f"🛡 Спамблок: <b>{label}</b>\n\n"
        "⏳ <b>Шаг 5/6</b> — сколько отлёг аккаунт?\n"
        "Например: <code>2 месяца</code>, <code>14 дней</code>, <code>полгода</code>.\n"
        "Или нажми «Пропустить».",
        reply_markup=kb
    )
    await c.answer()


@dp.callback_query(AddAccStates.otleg, F.data == "aa_otleg_skip")
async def cb_aa_otleg_skip(c: CallbackQuery, state: FSMContext):
    await state.update_data(otleg="")
    await state.set_state(AddAccStates.stock)
    await c.message.edit_text(
        "⏭ Отлёг пропущен.\n\n"
        "📥 <b>Шаг 6/6</b> — кидай сток.\n\n"
        "Одна строка = один аккаунт:\n"
        "<code>session_string|номер|пароль2FA|метка</code>\n"
        "или короче: <code>session_string</code>\n\n"
        "Можно несколько строк одним сообщением."
    )
    await c.answer()


@dp.message(AddAccStates.otleg)
async def msg_acc_otleg(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    otleg = "" if txt in ("-", "") else txt
    await state.update_data(otleg=otleg)
    await state.set_state(AddAccStates.stock)
    preview = f"<b>{html.escape(otleg)}</b>" if otleg else "<i>—</i>"
    await m.answer(
        f"⏳ Отлёг: {preview}\n\n"
        "📥 <b>Шаг 6/6</b> — кидай сток.\n\n"
        "Одна строка = один аккаунт:\n"
        "<code>session_string|номер|пароль2FA|метка</code>\n"
        "или короче: <code>session_string</code>\n\n"
        "Можно несколько строк одним сообщением."
    )


@dp.message(AddAccStates.stock)
async def msg_acc_stock(m: Message, state: FSMContext):
    data = await state.get_data()
    name = data.get("name")
    desc = data.get("desc", "")
    price = int(data.get("price", 0))
    has_sb = int(data.get("has_spamblock", 0))
    otleg = data.get("otleg", "")
    if not name:
        await state.clear()
        await m.answer("Сессия сброшена. Начни заново: /admin → «➕ Добавить аккаунт».")
        return

    parsed = parse_stock_lines(m.text or "")
    if not parsed:
        await m.answer(
            "❌ Не распознал строки стока.\n\n"
            "Формат: <code>session|phone|2fa|label</code>\n"
            "Попробуй ещё раз:"
        )
        return

    prod = await db_fetchone(
        "SELECT * FROM products WHERE LOWER(name)=LOWER(?) ORDER BY id DESC LIMIT 1",
        (name,)
    )
    if prod:
        prod_id = prod["id"]
        new_desc = desc if desc else (prod["description"] or "")
        await db_exec(
            "UPDATE products SET price=?, description=?, has_spamblock=?, otleg=? WHERE id=?",
            (price, new_desc, has_sb, otleg, prod_id)
        )
        created = False
    else:
        await db_exec(
            "INSERT INTO products(category_id, name, description, price, stock, has_spamblock, otleg) "
            "VALUES (0,?,?,?,0,?,?)",
            (name, desc, price, has_sb, otleg)
        )
        prod = await db_fetchone(
            "SELECT * FROM products WHERE LOWER(name)=LOWER(?) ORDER BY id DESC LIMIT 1",
            (name,)
        )
        prod_id = prod["id"]
        created = True

    added, skipped = await insert_stock(prod_id, parsed)
    fresh = await db_fetchone("SELECT * FROM products WHERE id=?", (prod_id,))
    await state.clear()

    parts = [
        "✅ <b>Готово</b>",
        "",
        f"🛍 Товар: <b>{html.escape(name)}</b>" + (" · новый" if created else " · обновлён"),
        "",
        product_details_block(fresh),
        "",
        f"💵 Цена: <b>{stars_for(fresh['price'])} ₽</b>",
        "",
        f"📥 Добавлено: <b>{added}</b>",
        f"⏭ Пропущено: <b>{skipped}</b>",
        f"📦 В наличии: <b>{fresh['stock']}</b>",
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить ещё", callback_data="adm_add_acc")],
        [InlineKeyboardButton(text="📦 К товару", callback_data=f"adm_prod_view:{prod_id}")],
        [_back("adm_main")],
    ])
    await m.answer("\n".join(parts), reply_markup=kb)

    try:
        subs = await db_fetchall("SELECT user_id FROM catalog_subs")
        if subs:
            notify_text = (
                "🔔 <b>Поступление</b>\n\n"
                f"🛍 <b>{html.escape(name)}</b> — {stars_for(fresh['price'])} ⭐\n"
                f"В наличии: <b>{fresh['stock']}</b>"
            )
            for s in subs:
                await _safe_send(
                    s["user_id"], notify_text,
                    InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="🛒 В каталог", callback_data="catalog")]
                    ])
                )
            await db_exec("DELETE FROM catalog_subs")
    except Exception as e:
        logging.warning("notify subs: %s", e)


# ---------------- админ: долив стока ----------------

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
    await state.update_data(prod_id=pid)
    await state.set_state(StockStates.lines)
    await c.message.edit_text(
        f"📥 <b>Добавить сток</b>\n\nТовар: <b>{html.escape(p['name'])}</b>\n\n"
        "Кидай строки — одна строка = один аккаунт.\n"
        "<code>session|phone|2fa|label</code> или просто <code>session</code>"
    )
    await c.answer()


@dp.message(StockStates.lines)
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
    prods = await db_fetchall(
        "SELECT id, name, description, price, stock, has_spamblock, otleg, created_at "
        "FROM products ORDER BY id"
    )
    stock = await db_fetchone("SELECT COALESCE(SUM(stock),0) AS n FROM products")
    sold = await db_fetchone("SELECT COUNT(*) AS n FROM stock_items WHERE sold=1")
    text = (
        f"🔧 Админка › 📦 <b>Товары</b>\n\n"
        f"🛍 Товаров: <b>{len(prods)}</b>\n"
        f"📦 В наличии: <b>{stock['n']}</b>\n"
        f"✅ Продано: <b>{sold['n']}</b>"
    )
    rows = []
    for p in prods:
        prefix = "🆕 " if _is_new(p) else ""
        label = _product_button_label(p, prefix)
        rows.append([InlineKeyboardButton(text=label, callback_data=f"adm_prod_view:{p['id']}")])
    rows.append([InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="adm_add_acc")])
    rows.append([_back("adm_main")])
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


async def _render_stock_list(c: CallbackQuery, pid: int, notice: str = ""):
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.message.edit_text(
            "Товар не найден.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_back("adm_products")]])
        )
        return
    items = await db_fetchall(
        "SELECT id, phone, password_2fa, label, session_alive, order_id, "
        "(reserved_until IS NOT NULL AND reserved_until > NOW()) AS is_reserved "
        "FROM stock_items WHERE product_id=? AND sold=0 ORDER BY id DESC LIMIT 50",
        (pid,)
    )
    if not items:
        text = f"📦 <b>Сток · {html.escape(p['name'])}</b>\n\n"
        if notice:
            text += f"<i>{notice}</i>\n\n"
        text += "<blockquote>Свободного стока нет.</blockquote>"
        await c.message.edit_text(
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_back(f"adm_prod_view:{pid}")]
            ])
        )
        return

    rows = []
    free_count = 0
    for it in items:
        if it["is_reserved"]:
            icon = "⏳"
        elif is_alive(it):
            icon = "🟢"
            free_count += 1
        else:
            icon = "🔴"
        phone = it["phone"] or "—"
        label = (it["label"] or "").strip()
        label_part = f" · {label}" if label else ""
        btn = f"🗑 {icon} #{it['id']} · {phone}{label_part}"
        if len(btn) > 64:
            btn = btn[:61] + "…"
        rows.append([_btn(btn, f"adm_stock_del:{pid}:{it['id']}", style=RED_STYLE)])

    rows.append([_btn(
        f"🗑 Удалить весь свободный сток ({free_count})",
        f"adm_stock_del_all:{pid}",
        style=RED_STYLE
    )])
    rows.append([_back(f"adm_prod_view:{pid}")])

    text = f"📦 <b>Сток · {html.escape(p['name'])}</b>\n\n"
    if notice:
        text += f"<i>{notice}</i>\n\n"
    text += (
        f"<i>Свободно: {len(items)} · без брони: {free_count}. "
        f"Тап по аккаунту — удалить.</i>\n\n"
        "🟢 живая · 🔴 мёртвая · ⏳ в брони"
    )
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("adm_prod_view:"))
async def cb_adm_prod_view(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Не найден", show_alert=True)
        return
    sold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=1", (pid,)
    )
    unsold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0", (pid,)
    )
    blocks = [
        f"🔧 Админка › 📦 Товары › <b>{html.escape(p['name'])}</b>",
        "",
        product_details_block(p),
        "",
        f"💵 Цена: <b>{stars_for(p['price'])} ₽</b>",
        f"📦 В наличии: <b>{unsold['n']}</b>",
        f"✅ Продано: <b>{sold['n']}</b>",
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Добавить сток", callback_data=f"adm_stock_this:{pid}")],
        [InlineKeyboardButton(
            text=f"📦 Управление стоком ({unsold['n']})",
            callback_data=f"adm_stock_list:{pid}"
        )],
        [InlineKeyboardButton(text="❌ Удалить товар", callback_data=f"adm_prod_del:{pid}")],
        [_back("adm_products")],
    ])
    await c.message.edit_text("\n".join(blocks), reply_markup=kb)
    await c.answer()


@dp.callback_query(F.data.startswith("adm_stock_list:"))
async def cb_adm_stock_list(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    pid = int(c.data.split(":")[1])
    await _render_stock_list(c, pid)
    await c.answer()


@dp.callback_query(F.data.startswith("adm_stock_del:"))
async def cb_adm_stock_del(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    _, pid_s, sid_s = c.data.split(":")
    pid, sid = int(pid_s), int(sid_s)
    it = await db_fetchone(
        "SELECT *, (reserved_until IS NOT NULL AND reserved_until > NOW()) AS is_reserved "
        "FROM stock_items WHERE id=? AND product_id=? AND sold=0",
        (sid, pid)
    )
    if not it:
        await c.answer("Уже удалён или не найден", show_alert=True)
        return
    if it["is_reserved"]:
        await c.answer(
            f"⏳ Зарезервирован под заказ #{it['order_id']} — нельзя удалить",
            show_alert=True
        )
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"✅ Удалить #{sid}", f"adm_stock_del_do:{pid}:{sid}", style=RED_STYLE)],
        [_back(f"adm_stock_list:{pid}")]
    ])
    await c.message.edit_text(
        f"🗑 <b>Удалить аккаунт #{sid}?</b>\n\n"
        f"📱 Номер: <code>{html.escape(it['phone'] or '—')}</code>\n"
        f"🔐 2FA: <code>{html.escape(it['password_2fa'] or '—')}</code>\n"
        f"🏷 Метка: {html.escape(it['label'] or '—')}\n"
        f"🔑 Сессия: <code>{mask(it['session_str'])}</code>\n\n"
        "<i>Действие необратимо — сессия пропадёт из стока.</i>",
        reply_markup=kb
    )
    await c.answer()


@dp.callback_query(F.data.startswith("adm_stock_del_do:"))
async def cb_adm_stock_del_do(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    _, pid_s, sid_s = c.data.split(":")
    pid, sid = int(pid_s), int(sid_s)
    res = await db_fetchone(
        "DELETE FROM stock_items WHERE id=? AND product_id=? AND sold=0 "
        "AND (reserved_until IS NULL OR reserved_until < NOW()) RETURNING id",
        (sid, pid)
    )
    if not res:
        await c.answer("Нельзя удалить — уже в брони или удалён", show_alert=True)
        return
    await db_exec(
        "UPDATE products SET stock = "
        "(SELECT COUNT(*) FROM stock_items WHERE product_id=? AND sold=0) WHERE id=?",
        (pid, pid)
    )
    await c.answer(f"Удалён #{sid}")
    await _render_stock_list(c, pid, notice=f"Удалён аккаунт #{sid}")


@dp.callback_query(F.data.startswith("adm_stock_del_all:"))
async def cb_adm_stock_del_all(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Товар не найден", show_alert=True)
        return
    cnt = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0 "
        "AND (reserved_until IS NULL OR reserved_until < NOW())",
        (pid,)
    )
    n = int(cnt["n"])
    if n < 1:
        await c.answer("Нет свободного стока для удаления", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"✅ Удалить весь сток ({n})", f"adm_stock_del_all_do:{pid}", style=RED_STYLE)],
        [_back(f"adm_stock_list:{pid}")]
    ])
    await c.message.edit_text(
        f"🗑 <b>Удалить весь свободный сток?</b>\n\n"
        f"Товар: <b>{html.escape(p['name'])}</b>\n"
        f"Будет удалено: <b>{n}</b> сессий\n\n"
        "<i>Проданные и забронированные под заказы не затрагиваются.</i>",
        reply_markup=kb
    )
    await c.answer()


@dp.callback_query(F.data.startswith("adm_stock_del_all_do:"))
async def cb_adm_stock_del_all_do(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    pid = int(c.data.split(":")[1])
    rows = await db_fetchall(
        "DELETE FROM stock_items WHERE product_id=? AND sold=0 "
        "AND (reserved_until IS NULL OR reserved_until < NOW()) RETURNING id",
        (pid,)
    )
    n = len(rows)
    await db_exec(
        "UPDATE products SET stock = "
        "(SELECT COUNT(*) FROM stock_items WHERE product_id=? AND sold=0) WHERE id=?",
        (pid, pid)
    )
    await c.answer(f"Удалено {n}")
    await _render_stock_list(c, pid, notice=f"Удалено сессий: {n}")


@dp.callback_query(F.data.startswith("adm_prod_del:"))
async def cb_adm_prod_del(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    pid = int(c.data.split(":")[1])
    p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        await c.answer("Не найден", show_alert=True)
        return
    sold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=1", (pid,)
    )
    free = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0 "
        "AND (reserved_until IS NULL OR reserved_until < NOW())",
        (pid,)
    )
    reserved = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=0 "
        "AND reserved_until IS NOT NULL AND reserved_until >= NOW()",
        (pid,)
    )
    sold_n, free_n, res_n = int(sold["n"]), int(free["n"]), int(reserved["n"])

    if sold_n > 0:
        await c.message.edit_text(
            f"❌ <b>Товар нельзя удалить</b>\n\n"
            f"Товар: <b>{html.escape(p['name'])}</b>\n"
            f"✅ Проданных аккаунтов: <b>{sold_n}</b>\n\n"
            "<i>Проданные аккаунты показываются покупателям в «🗝 Аккаунты». "
            "Удаление товара сломает им выдачу. Убери только свободный сток.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_back(f"adm_prod_view:{pid}")]
            ])
        )
        await c.answer()
        return

    if res_n > 0:
        await c.message.edit_text(
            f"⏳ <b>Есть забронированные аккаунты</b>\n\n"
            f"Товар: <b>{html.escape(p['name'])}</b>\n"
            f"Забронировано под заказы: <b>{res_n}</b>\n\n"
            "<i>Подожди, пока истечёт бронь (15 минут), или сними её — потом удаляй.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_back(f"adm_prod_view:{pid}")]
            ])
        )
        await c.answer()
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"✅ Удалить товар и {free_n} сессий", f"adm_prod_del_do:{pid}", style=RED_STYLE)],
        [_back(f"adm_prod_view:{pid}")]
    ])
    await c.message.edit_text(
        f"🗑 <b>Удалить товар?</b>\n\n"
        f"🛍 <b>{html.escape(p['name'])}</b>\n"
        f"📦 Свободный сток: <b>{free_n}</b>\n\n"
        "<i>Товар и весь свободный сток будут удалены. Восстановить нельзя.</i>",
        reply_markup=kb
    )
    await c.answer()


@dp.callback_query(F.data.startswith("adm_prod_del_do:"))
async def cb_adm_prod_del_do(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    pid = int(c.data.split(":")[1])
    sold = await db_fetchone(
        "SELECT COUNT(*) AS n FROM stock_items WHERE product_id=? AND sold=1", (pid,)
    )
    if int(sold["n"]) > 0:
        await c.answer("Появились проданные — удаление отменено", show_alert=True)
        return
    await db_exec("DELETE FROM stock_items WHERE product_id=? AND sold=0", (pid,))
    await db_exec("DELETE FROM products WHERE id=?", (pid,))
    await c.answer("Товар удалён")
    await c.message.edit_text(
        "✅ <b>Товар удалён.</b>\n\n"
        "<i>Свободный сток тоже удалён.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_back("adm_products")]
        ])
    )


# ---------------- админ: заказы ----------------

@dp.callback_query(F.data == "adm_orders")
async def cb_adm_orders(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    orders = await db_fetchall("SELECT * FROM orders ORDER BY id DESC LIMIT 20")
    if not orders:
        await c.message.edit_text(
            "🔧 Админка › 🧾 <b>Заказы</b>\n\n"
            "┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n\n"
            "Пусто.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_back("adm_main")]
            ])
        )
        await c.answer()
        return
    lines = [
        f"#{o['id']} — {o['status']} — {stars_for(o['total'])} ⭐ — user {o['user_id']}"
        for o in orders
    ]
    await c.message.edit_text(
        "🔧 Админка › 🧾 <b>Заказы</b>\n\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_back("adm_main")]
        ])
    )
    await c.answer()


# ---------------- админ: возврат ----------------

@dp.callback_query(F.data == "adm_refund")
async def cb_adm_refund(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await state.set_state(RefundStates.order_id)
    await c.message.edit_text(
        "💸 <b>Возврат по заказу</b>\n\n"
        "Введи номер заказа, например <code>42</code>:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [_back("adm_main")]
        ])
    )
    await c.answer()


@dp.message(RefundStates.order_id)
async def msg_refund_order(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return
    txt = (m.text or "").strip().lstrip("#")
    if not txt.isdigit():
        await m.answer("Нужен номер заказа. Ещё раз:")
        return
    oid = int(txt)
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        await m.answer(f"❌ Заказ #{oid} не найден. Введи другой номер или /cancel:")
        return

    await state.clear()

    items = await db_fetchall(
        "SELECT name, quantity, price FROM order_items WHERE order_id=?", (oid,)
    )
    items_text = "\n".join(
        f"• {html.escape(it['name'])} ×{it['quantity']} — {it['price'] * it['quantity']:.0f} ⭐"
        for it in items
    ) or "<i>позиций нет</i>"

    stars = stars_for(order["total"])
    charge_id = order["charge_id"] or ""
    pay_method = "⭐ звёзды" if charge_id else "💰 баланс"
    status = order["status"]

    can_refund_stars = bool(charge_id) and status in ("paid", "rejected")
    can_refund_balance = (not charge_id) and status == "paid"
    already_done = status == "refunded"
    nothing_to_do = status in ("awaiting_payment", "cancelled") or (
        status == "rejected" and not charge_id
    )

    buttons = []
    if already_done:
        buttons.append([_btn("Уже возвращён", "noop", style=RED_STYLE)])
    elif nothing_to_do:
        hint = (
            "оплата не совершалась"
            if status in ("awaiting_payment", "cancelled")
            else "с баланса вернулось автоматически"
        )
        buttons.append([_btn(f"Возврат не нужен · {hint}"[:64], "noop", style=RED_STYLE)])
    else:
        if can_refund_stars:
            buttons.append([_btn(
                f"✅ Вернуть звёзды · {stars} ⭐",
                f"refund_do:{oid}:stars",
                style=GREEN_STYLE,
            )])
        if can_refund_balance:
            buttons.append([_btn(
                f"✅ Вернуть на баланс · {stars} ₽",
                f"refund_do:{oid}:balance",
                style=GREEN_STYLE,
            )])
        if status == "paid":
            buttons.append([_btn(
                "💀 Возврат + выйти из аккаунтов",
                f"refund_kill:{oid}",
                style=RED_STYLE,
            )])

    buttons.append([_back("adm_main")])

    text = (
        f"💸 <b>Возврат · заказ #{oid}</b>\n\n"
        f"Юзер: <code>{order['user_id']}</code>\n"
        f"Статус: <b>{status}</b>\n"
        f"Оплачено: <b>{stars} ⭐</b> · {pay_method}\n"
    )
    if charge_id:
        text += f"charge: <code>{charge_id}</code>\n"
    text += f"\n{items_text}"

    await m.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def _do_stars_refund(oid: int):
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        return False, "заказ не найден"
    if order["status"] == "refunded":
        return False, "уже возвращён"
    charge_id = order["charge_id"] or ""
    if not charge_id:
        return False, "нет charge_id — оплата была с баланса"
    try:
        await bot.refund_star_payment(
            user_id=order["user_id"],
            telegram_payment_charge_id=charge_id,
        )
        return True, None
    except Exception as e:
        return False, f"Telegram: {e}"


async def _do_balance_refund(oid: int):
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        return False, "заказ не найден"
    if order["status"] == "refunded":
        return False, "уже возвращён"
    if order["charge_id"]:
        return False, "оплачен звёздами, не с баланса"
    await add_balance(order["user_id"], stars_for(order["total"]))
    return True, None


@dp.callback_query(F.data.startswith("refund_do:"))
async def cb_refund_do(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    _, oid_s, method = c.data.split(":")
    oid = int(oid_s)
    await c.answer("Обрабатываю возврат…")

    if method == "stars":
        ok, err = await _do_stars_refund(oid)
    else:
        ok, err = await _do_balance_refund(oid)

    if not ok:
        await c.message.answer(f"❌ Возврат #{oid} не выполнен: {err}")
        return

    await db_exec("UPDATE orders SET status='refunded' WHERE id=?", (oid,))
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    stars = stars_for(order["total"])

    if method == "stars":
        user_msg = (
            f"💸 Возврат по заказу #{oid}: <b>{stars} ⭐</b>\n"
            "Звёзды вернутся на твой счёт Telegram в течение пары дней."
        )
    else:
        user_msg = (
            f"💸 Возврат по заказу #{oid}: <b>{stars} ₽</b>\n"
            "Сумма зачислена обратно на баланс бота."
        )
    await _safe_send(order["user_id"], user_msg, await main_kb(order["user_id"]))

    await c.message.edit_text(
        f"✅ Возврат по заказу #{oid} выполнен.\n"
        f"Сумма: <b>{stars} ⭐</b> ({method})\n"
        f"Статус: <b>refunded</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_back("adm_main")]])
    )


@dp.callback_query(F.data.startswith("refund_kill:"))
async def cb_refund_kill(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True)
        return
    oid = int(c.data.split(":")[1])
    order = await db_fetchone("SELECT * FROM orders WHERE id=?", (oid,))
    if not order:
        await c.message.answer("Заказ не найден")
        return
    if order["status"] != "paid":
        await c.message.answer(
            f"Заказ #{oid} не в статусе paid (сейчас {order['status']}). "
            "Обычный возврат — на предыдущем экране."
        )
        return

    await c.answer("Возврат + выход из аккаунтов…")

    method = "stars" if order["charge_id"] else "balance"
    if method == "stars":
        ok, err = await _do_stars_refund(oid)
    else:
        ok, err = await _do_balance_refund(oid)
    if not ok:
        await c.message.answer(f"❌ Возврат #{oid} не выполнен: {err}")
        return

    bundles = await db_fetchall(
        "SELECT si.id AS sid, si.session_str FROM order_bundles ob "
        "JOIN stock_items si ON si.id = ob.stock_id WHERE ob.order_id=?",
        (oid,)
    )
    api_id, api_hash = await resolve_api(None)
    killed = 0
    for b in bundles:
        try:
            res_ok, _ = await tg_logout_all(b["session_str"], api_id, api_hash)
            if res_ok:
                killed += 1
        except Exception:
            pass
        await db_exec("UPDATE stock_items SET session_alive=0 WHERE id=?", (b["sid"],))

    await db_exec("UPDATE orders SET status='refunded' WHERE id=?", (oid,))
    stars = stars_for(order["total"])

    await _safe_send(
        order["user_id"],
        f"💸 Возврат по заказу #{oid}: <b>{stars} ⭐</b>\n"
        "Аккаунты из заказа деактивированы (сессии завершены).",
        await main_kb(order["user_id"])
    )

    await c.message.edit_text(
        f"✅ Возврат по заказу #{oid}: <b>{stars} ⭐</b> ({method})\n"
        f"🚪 Сессий завершено: <b>{killed}</b> из {len(bundles)}\n"
        f"Статус: <b>refunded</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_back("adm_main")]])
    )


# ---------------- админ: TG-аккаунты ----------------

def tg_list_kb(rows):
    kb = []
    for r in rows:
        label = f"#{r['id']} {r['country'] or '?'} {r['phone'] or ''}".strip()
        kb.append([InlineKeyboardButton(text=label, callback_data=f"tg_card:{r['id']}")])
    kb.append([InlineKeyboardButton(text="➕ Добавить аккаунты", callback_data="tg_add")])
    kb.append([_back("adm_main")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def tg_card_kb(aid: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Получить код входа", callback_data=f"tg_get:{aid}")],
        [InlineKeyboardButton(text="📖 Последний код", callback_data=f"tg_last:{aid}"),
         InlineKeyboardButton(text="⚙️ API", callback_data=f"tg_api:{aid}")],
        [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"tg_del:{aid}")],
        [_back("adm_tg")]
    ])


async def tg_card_text(row) -> str:
    eff_id, eff_hash = await resolve_api(row)
    own_id = int(row["api_id"] or 0)
    own_hash = row["api_hash"] or ""
    api_line = f"API ID: <code>{eff_id}</code> ({'свой' if own_id else 'глобальный'})"
    hash_line = f"API Hash: <code>{mask(eff_hash)}</code> ({'свой' if own_hash else 'глобальный'})"
    return (
        f"🔧 Админка › 👤 <b>Аккаунт #{row['id']}</b>\n\n"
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
        await c.message.edit_text(
            "🔧 Админка › 👤 <b>Аккаунты TG</b>\n\nПока пусто.",
            reply_markup=tg_list_kb([])
        )
        await c.answer()
        return
    await c.message.edit_text(
        f"🔧 Админка › 👤 <b>Аккаунты TG</b> ({len(rows)})",
        reply_markup=tg_list_kb(rows)
    )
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
            "VALUES (?,?,?,?,?,?,?)",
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
    await c.message.edit_text(
        f"🔧 Админка › 👤 <b>Аккаунты TG</b> ({len(rows)})",
        reply_markup=tg_list_kb(rows)
    )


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
        [_back(f"tg_card:{aid}")]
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
        "🔧 Админка › ⚙️ <b>API ID / API Hash</b>\n\n"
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
        [_back("adm_main")]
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


# ---------------- Render health + webhook server ----------------

async def maybe_start_health():
    port = os.getenv("PORT", "").strip()
    if not port:
        return None

    async def handle_health(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/crypto-webhook", handle_crypto_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port))
    await site.start()
    logging.info("health + webhook on :%s (%s)", port, WEBHOOK_URL)
    return runner


# ---------------- main ----------------

async def set_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="Меню"),
        BotCommand(command="admin", description="Админка"),
        BotCommand(command="cancel", description="Отмена"),
    ])
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as e:
        logging.warning("menu button: %s", e)


async def main():
    await init_pool()
    await init_db()
    await maybe_start_health()
    await set_commands()
    asyncio.create_task(cleanup_reservations())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
