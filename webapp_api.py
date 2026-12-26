# language: Python 3.11+, file: webapp_api.py
# Mini App: /app → webapp/index.html; /api/* → JSON.
# Валидация Telegram WebApp initData (HMAC-SHA256). Локально: WEBAPP_DEV_USER=123456.
# Правило: WEBAPP_URL в env = https://<host>/app

import hashlib
import hmac
import json
import logging
import os
from datetime import datetime
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


def _verify_init_data(init_data: str, bot_token: str):
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received = pairs.pop("hash", "")
        if not received:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received):
            return None
        user = json.loads(pairs.get("user") or "{}")
        return int(user["id"]) if "id" in user else None
    except Exception:
        return None


def register_webapp(app: web.Application, ctx: dict) -> None:
    db_fetchall = ctx["db_fetchall"]
    db_fetchone = ctx["db_fetchone"]
    db_exec = ctx["db_exec"]
    bot = ctx["bot"]
    admin_ids = ctx["ADMIN_IDS"]
    bot_token = ctx["BOT_TOKEN"]
    dev_uid = int(os.getenv("WEBAPP_DEV_USER", "0") or 0)
    webapp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")
    index_path = os.path.join(webapp_dir, "index.html")

    def resolve_uid(request) -> int | None:
        uid = _verify_init_data(request.headers.get("X-Init-Data", ""), bot_token)
        if uid is None and dev_uid:
            uid = dev_uid
        return uid

    def require_uid(request) -> int:
        uid = resolve_uid(request)
        if not uid:
            raise web.HTTPUnauthorized(text="no auth", content_type="text/plain")
        return uid

    # --- routes ---

    async def index(_request):
        if not os.path.isfile(index_path):
            logging.error("webapp/index.html not found at %s", index_path)
            return web.Response(
                text="<h1>500: webapp/index.html missing</h1>",
                content_type="text/html",
                status=500,
            )
        return web.FileResponse(index_path)

    async def api_me(request):
        uid = require_uid(request)
        init_data = request.headers.get("X-Init-Data", "")
        try:
            pairs = dict(parse_qsl(init_data, keep_blank_values=True))
            user = json.loads(pairs.get("user") or "{}")
        except Exception:
            user = {}
        return web.json_response({
            "user_id": uid,
            "username": user.get("username", ""),
            "first_name": user.get("first_name", ""),
            "last_name": user.get("last_name", ""),
        })

    async def api_catalog(request):
        require_uid(request)
        rows = await db_fetchall("""
            SELECT p.id, p.category_id, p.name, p.description, p.price, p.stock,
                   COALESCE(c.name, '') AS category_name
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            ORDER BY p.id
        """)
        return web.json_response({
            "products": [{
                "id": int(r["id"]),
                "category_id": int(r["category_id"] or 0),
                "category_name": r["category_name"] or "",
                "name": r["name"],
                "description": r["description"] or "",
                "price": float(r["price"]),
                "stock": int(r["stock"] or 0),
            } for r in rows]
        })

    async def api_cart(request):
        uid = require_uid(request)
        rows = await db_fetchall("""
            SELECT c.product_id, c.quantity, p.name, p.price
            FROM cart c JOIN products p ON p.id = c.product_id
            WHERE c.user_id = ?
        """, (uid,))
        items = [{
            "product_id": int(r["product_id"]),
            "name": r["name"],
            "price": float(r["price"]),
            "quantity": int(r["quantity"]),
            "subtotal": float(r["price"]) * int(r["quantity"]),
        } for r in rows]
        return web.json_response({"items": items, "total": sum(i["subtotal"] for i in items)})

    async def api_cart_add(request):
        uid = require_uid(request)
        body = await request.json()
        pid = int(body.get("product_id", 0))
        p = await db_fetchone("SELECT * FROM products WHERE id=?", (pid,))
        if not p or int(p["stock"] or 0) <= 0:
            return web.json_response({"ok": False, "error": "out_of_stock"}, status=400)
        existing = await db_fetchone(
            "SELECT quantity FROM cart WHERE user_id=? AND product_id=?", (uid, pid)
        )
        if existing:
            new_qty = int(existing["quantity"]) + 1
            if new_qty > int(p["stock"]):
                return web.json_response({"ok": False, "error": "not_enough"}, status=400)
            await db_exec("UPDATE cart SET quantity=quantity+1 WHERE user_id=? AND product_id=?", (uid, pid))
        else:
            new_qty = 1
            await db_exec("INSERT INTO cart(user_id, product_id, quantity) VALUES(?,?,1)", (uid, pid))
        return web.json_response({"ok": True, "quantity": new_qty})

    async def api_cart_remove(request):
        uid = require_uid(request)
        body = await request.json()
        pid = int(body.get("product_id", 0))
        await db_exec("DELETE FROM cart WHERE user_id=? AND product_id=?", (uid, pid))
        return web.json_response({"ok": True})

    async def api_checkout(request):
        uid = require_uid(request)
        items = await db_fetchall("""
            SELECT c.product_id, c.quantity, p.name, p.price, p.stock
            FROM cart c JOIN products p ON p.id = c.product_id
            WHERE c.user_id = ?
        """, (uid,))
        if not items:
            return web.json_response({"ok": False, "error": "empty_cart"}, status=400)
        for it in items:
            if int(it["quantity"]) > int(it["stock"] or 0):
                return web.json_response(
                    {"ok": False, "error": f"not_enough:{it['name']}"}, status=400
                )
        total = sum(float(it["price"]) * int(it["quantity"]) for it in items)
        await db_exec(
            "INSERT INTO orders(user_id, status, total, created_at) VALUES(?,?,?,?)",
            (uid, "awaiting_payment", total, datetime.utcnow().isoformat())
        )
        order = await db_fetchone(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)
        )
        for it in items:
            await db_exec(
                "INSERT INTO order_items(order_id, product_id, name, quantity, price) VALUES(?,?,?,?,?)",
                (order["id"], it["product_id"], it["name"], int(it["quantity"]), float(it["price"]))
            )
        await db_exec("DELETE FROM cart WHERE user_id=?", (uid,))
        return web.json_response({"ok": True, "order_id": int(order["id"]), "total": total})

    async def api_order_paid(request):
        uid = require_uid(request)
        body = await request.json()
        oid = int(body.get("order_id", 0))
        order = await db_fetchone("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, uid))
        if not order:
            return web.json_response({"ok": False, "error": "not_found"}, status=404)
        if order["status"] != "awaiting_payment":
            return web.json_response({"ok": False, "error": "bad_status"}, status=400)
        await db_exec("UPDATE orders SET status='awaiting_confirmation' WHERE id=?", (oid,))
        items = await db_fetchall(
            "SELECT name, quantity, price FROM order_items WHERE order_id=?", (oid,)
        )
        lines = "\n".join(
            f"• {it['name']} ×{it['quantity']} — {float(it['price'])*int(it['quantity']):.0f}₽"
            for it in items
        )
        admin_text = (
            f"🔔 <b>Оплата заявлена (Mini App)</b>\n"
            f"Заказ #{oid}, юзер <code>{uid}</code>\n"
            f"Сумма: <b>{float(order['total']):.0f}₽</b>\n\n{lines}"
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"adm_confirm:{oid}"),
             InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_reject:{oid}")]
        ])
        for aid in admin_ids:
            try:
                await bot.send_message(aid, admin_text, reply_markup=kb)
            except Exception:
                pass
        return web.json_response({"ok": True})

    async def api_orders(request):
        uid = require_uid(request)
        orders = await db_fetchall(
            "SELECT id, status, total, created_at FROM orders "
            "WHERE user_id=? ORDER BY id DESC LIMIT 30", (uid,)
        )
        result = []
        for o in orders:
            items = await db_fetchall(
                "SELECT name, quantity, price FROM order_items WHERE order_id=?", (o["id"],)
            )
            result.append({
                "id": int(o["id"]),
                "status": o["status"],
                "total": float(o["total"]),
                "created_at": o["created_at"],
                "items": [{
                    "name": it["name"],
                    "quantity": int(it["quantity"]),
                    "price": float(it["price"]),
                } for it in items]
            })
        return web.json_response({"orders": result})

    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    app.router.add_get("/webapp", index)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/catalog", api_catalog)
    app.router.add_get("/api/cart", api_cart)
    app.router.add_post("/api/cart/add", api_cart_add)
    app.router.add_post("/api/cart/remove", api_cart_remove)
    app.router.add_post("/api/checkout", api_checkout)
    app.router.add_post("/api/order/paid", api_order_paid)
    app.router.add_get("/api/orders", api_orders)
