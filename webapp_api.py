# language: Python 3.11+, file: webapp_api.py
# API Mini App + раздача index.html. Валидация initData по HMAC.
# Подключается в bot.py: register_webapp(app, globals())

import asyncio
import hashlib
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

CODE_TASKS: dict[str, dict] = {}


def validate_init_data(init_data: str, bot_token: str):
    if not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    hash_ = pairs.pop("hash", None)
    if not hash_:
        return None
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, hash_):
        return None
    try:
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None


def _auth(request, ctx):
    init_data = request.headers.get("X-Init-Data", "")
    user = validate_init_data(init_data, ctx.get("BOT_TOKEN", ""))
    if user and user.get("id"):
        return user
    debug_uid = os.getenv("WEBAPP_DEBUG_USER_ID", "").strip()
    if debug_uid.isdigit():
        return {"id": int(debug_uid), "first_name": "Debug", "username": "debug"}
    return None


async def _body(request):
    try:
        return await request.json()
    except Exception:
        return {}


async def serve_index(request):
    path = os.path.join(os.path.dirname(__file__), "webapp", "index.html")
    if not os.path.exists(path):
        return web.Response(text="webapp/index.html not found", status=404)
    with open(path, "r", encoding="utf-8") as f:
        html = f.read()
    return web.Response(
        text=html, content_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
    )


async def api_catalog(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    cats = await ctx["db_fetchall"]("SELECT id, name FROM categories ORDER BY id")
    prods = await ctx["db_fetchall"](
        "SELECT id, category_id, name, description, price, stock FROM products ORDER BY id"
    )
    return web.json_response({
        "user": user,
        "categories": [dict(r) for r in cats],
        "products": [dict(r) for r in prods],
    })


async def _cart_payload(ctx, uid):
    items = await ctx["db_fetchall"](
        "SELECT c.product_id, c.quantity, p.name, p.price, p.stock "
        "FROM cart c JOIN products p ON p.id = c.product_id WHERE c.user_id=?",
        (uid,)
    )
    return {"items": [dict(r) for r in items]}


async def api_cart_get(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    return web.json_response(await _cart_payload(ctx, user["id"]))


async def api_cart_add(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    data = await _body(request)
    try:
        pid = int(data.get("product_id", 0))
        qty = max(1, int(data.get("quantity", 1)))
    except Exception:
        return web.json_response({"error": "bad params"}, status=400)

    p = await ctx["db_fetchone"]("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        return web.json_response({"error": "Товар не найден"}, status=404)
    existing = await ctx["db_fetchone"](
        "SELECT quantity FROM cart WHERE user_id=? AND product_id=?", (uid, pid)
    )
    new_qty = (existing["quantity"] if existing else 0) + qty
    if new_qty > p["stock"]:
        return web.json_response({"error": f"В наличии только {p['stock']}"}, status=400)
    if existing:
        await ctx["db_exec"](
            "UPDATE cart SET quantity=? WHERE user_id=? AND product_id=?", (new_qty, uid, pid)
        )
    else:
        await ctx["db_exec"](
            "INSERT INTO cart(user_id, product_id, quantity) VALUES(?,?,?)", (uid, pid, new_qty)
        )
    return web.json_response({"ok": True, **await _cart_payload(ctx, uid)})


async def api_cart_update(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    data = await _body(request)
    try:
        pid = int(data.get("product_id", 0))
        qty = int(data.get("quantity", 0))
    except Exception:
        return web.json_response({"error": "bad params"}, status=400)

    if qty <= 0:
        await ctx["db_exec"](
            "DELETE FROM cart WHERE user_id=? AND product_id=?", (uid, pid)
        )
        return web.json_response({"ok": True, **await _cart_payload(ctx, uid)})

    p = await ctx["db_fetchone"]("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        return web.json_response({"error": "Товар не найден"}, status=404)
    if qty > p["stock"]:
        return web.json_response({"error": f"В наличии только {p['stock']}"}, status=400)
    await ctx["db_exec"](
        "UPDATE cart SET quantity=? WHERE user_id=? AND product_id=?", (qty, uid, pid)
    )
    return web.json_response({"ok": True, **await _cart_payload(ctx, uid)})


async def api_cart_clear(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    await ctx["db_exec"]("DELETE FROM cart WHERE user_id=?", (user["id"],))
    return web.json_response({"ok": True, "items": []})


async def api_order_create(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]

    items = await ctx["db_fetchall"](
        "SELECT c.product_id, c.quantity, p.name, p.price "
        "FROM cart c JOIN products p ON p.id = c.product_id WHERE c.user_id=?",
        (uid,)
    )
    if not items:
        return web.json_response({"error": "Корзина пуста"}, status=400)

    total = sum(it["price"] * it["quantity"] for it in items)
    await ctx["db_exec"](
        "INSERT INTO orders(user_id, status, total, created_at) VALUES(?,?,?,?)",
        (uid, "awaiting_payment", total, ctx["datetime"].utcnow().isoformat())
    )
    order = await ctx["db_fetchone"](
        "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)
    )
    for it in items:
        await ctx["db_exec"](
            "INSERT INTO order_items(order_id, product_id, name, quantity, price) VALUES(?,?,?,?,?)",
            (order["id"], it["product_id"], it["name"], it["quantity"], it["price"])
        )
    await ctx["db_exec"]("DELETE FROM cart WHERE user_id=?", (uid,))
    return web.json_response({"order_id": order["id"], "total": total})


async def api_order_paid(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    oid = int(request.match_info["oid"])
    order = await ctx["db_fetchone"](
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='awaiting_payment'", (oid, uid)
    )
    if not order:
        return web.json_response({"error": "Заказ не найден или уже обработан"}, status=400)

    await ctx["db_exec"]("UPDATE orders SET status='awaiting_confirmation' WHERE id=?", (oid,))
    items = await ctx["db_fetchall"](
        "SELECT name, quantity, price FROM order_items WHERE order_id=?", (oid,)
    )
    lines = "\n".join(
        f"• {it['name']} ×{it['quantity']} — {it['price']*it['quantity']:.0f}$" for it in items
    )
    admin_text = (
        f"🔔 <b>Оплата заявлена (Mini App)</b>\n"
        f"Заказ #{oid}, юзер <code>{uid}</code>\n"
        f"Сумма: <b>{order['total']:.0f}$</b>\n\n{lines}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"adm_confirm:{oid}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm_reject:{oid}")]
    ])
    for aid in ctx["ADMIN_IDS"]:
        try:
            await ctx["bot"].send_message(aid, admin_text, reply_markup=kb)
        except Exception:
            pass
    return web.json_response({"ok": True})


async def api_orders(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    orders = await ctx["db_fetchall"](
        "SELECT id, status, total, created_at FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 50",
        (uid,)
    )
    result = []
    for o in orders:
        items = await ctx["db_fetchall"](
            "SELECT name, quantity, price FROM order_items WHERE order_id=?", (o["id"],)
        )
        d = dict(o)
        d["items"] = [dict(i) for i in items]
        result.append(d)
    return web.json_response({"orders": result})


async def api_order_bundles(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    oid = int(request.match_info["oid"])
    order = await ctx["db_fetchone"](
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='paid'", (oid, uid)
    )
    if not order:
        return web.json_response({"error": "Нет оплаченного заказа"}, status=400)
    rows = await ctx["db_fetchall"](
        "SELECT si.id, si.phone, si.password_2fa, si.label FROM order_bundles ob "
        "JOIN stock_items si ON si.id = ob.stock_id WHERE ob.order_id=? ORDER BY ob.id",
        (oid,)
    )
    return web.json_response({
        "bundles": [
            {"id": r["id"], "phone": r["phone"] or "—", "password_2fa": r["password_2fa"] or "", "label": r["label"] or ""}
            for r in rows
        ]
    })


async def api_order_code(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    uid = user["id"]
    oid = int(request.match_info["oid"])
    data = await _body(request)

    order = await ctx["db_fetchone"](
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='paid'", (oid, uid)
    )
    if not order:
        return web.json_response({"error": "Нет оплаченного заказа"}, status=400)

    bundle_id = data.get("bundle_id")
    if bundle_id:
        b = await ctx["db_fetchone"](
            "SELECT si.session_str FROM order_bundles ob "
            "JOIN stock_items si ON si.id = ob.stock_id "
            "WHERE ob.order_id=? AND si.id=?", (oid, int(bundle_id))
        )
    else:
        b = await ctx["db_fetchone"](
            "SELECT si.session_str FROM order_bundles ob "
            "JOIN stock_items si ON si.id = ob.stock_id "
            "WHERE ob.order_id=? ORDER BY ob.id DESC LIMIT 1", (oid,)
        )
    if not b:
        return web.json_response({"error": "Аккаунт не найден"}, status=404)

    api_id, api_hash = await ctx["resolve_api"](None)
    task_id = f"{oid}-{int(time.time() * 1000)}"
    CODE_TASKS[task_id] = {"status": "pending"}

    async def runner():
        try:
            code, err = await ctx["tg_wait_code"](
                b["session_str"], time.time() - 300, api_id, api_hash,
                timeout=120, interval=3
            )
            if code:
                CODE_TASKS[task_id] = {"status": "done", "code": code}
            else:
                CODE_TASKS[task_id] = {"status": "error", "error": err or "код не пришёл"}
        except Exception as e:
            CODE_TASKS[task_id] = {"status": "error", "error": str(e)}

    asyncio.create_task(runner())
    return web.json_response({"task_id": task_id})


async def api_code_status(request):
    ctx = request.app["ctx"]
    user = _auth(request, ctx)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    task_id = request.match_info["task_id"]
    return web.json_response(CODE_TASKS.get(task_id, {"status": "error", "error": "задача не найдена"}))


def register_webapp(app: web.Application, ctx: dict):
    app["ctx"] = ctx
    app.router.add_get("/app", serve_index)
    app.router.add_get("/app/", serve_index)
    app.router.add_get("/api/catalog", api_catalog)
    app.router.add_get("/api/cart", api_cart_get)
    app.router.add_post("/api/cart/add", api_cart_add)
    app.router.add_post("/api/cart/update", api_cart_update)
    app.router.add_post("/api/cart/clear", api_cart_clear)
    app.router.add_post("/api/order", api_order_create)
    app.router.add_post("/api/order/{oid}/paid", api_order_paid)
    app.router.add_get("/api/orders", api_orders)
    app.router.add_get("/api/order/{oid}/bundles", api_order_bundles)
    app.router.add_post("/api/order/{oid}/code", api_order_code)
    app.router.add_get("/api/code/{task_id}", api_code_status)
