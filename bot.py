import os, json, time, threading, io, uuid, asyncio
import qrcode
import requests
from flask import Flask
from telegram import Update, MessageEntity, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (ApplicationBuilder, CommandHandler, MessageHandler,
                           CallbackQueryHandler, ContextTypes, filters)

# ---------------- Config (set these in Render environment variables) ----------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
GWX_API_KEY = os.environ["GWX_API_KEY"]          # Gateway X API key
GWX_SERVER_URL = os.environ["GWX_SERVER_URL"].rstrip("/")  # e.g. https://mdxm85djgi.apps.bot-hosting.cloud
PORT = int(os.environ.get("PORT", 10000))         # Render gives you this automatically
DATA_FILE = "bot_data.json"

VERIFY_INTERVAL = 5          # seconds between auto-verify checks
ORDER_EXPIRY_SECONDS = 15 * 60  # stop checking after 15 minutes

# ---------------- Premium emoji map (same style as your sample) ----------------
EMOJI = {
    "premium": "💎", "deal": "💰", "rate": "📈", "fee": "💵",
    "total": "✅", "chart": "📊", "calculator": "🧩", "welcome": "🚀",
    "user": "👤", "id": "🆔", "admin": "👑", "status": "🏆",
    "warning": "🔴", "online": "🟢", "pointer": "👉",
    "transaction": "🛍", "error": "❌", "escrow": "💼", "pay": "💳",
    "wait": "⏳",
}
# Real Telegram Premium custom-emoji document ids go here, hardcoded.
# IMPORTANT: these ids are NOT something I (Claude) can generate. Each one is a real
# Telegram "document_id" tied to an actual emoji that exists in your own Telegram
# Premium account. To get real ones: on Telegram Desktop, open the emoji panel,
# find a premium (animated, diamond-marked) emoji, right-click it isn't directly
# copyable from there either -- the simplest working method is to send that emoji
# to any bot that echoes message entities (e.g. @RawDataBot or @ShowJsonBot), then
# read the "custom_emoji_id" field from the JSON it replies with, and paste that
# number below for the matching key. Leave a key's value as "" (empty) to use the
# plain unicode emoji instead -- that is always safe and never breaks anything.
CUSTOM_ID = {
    "premium": "5427168083074628963", "deal": "4958926882994127612",
    "rate": "5244837092042750681", "fee": "4956601935592424315",
    "total": "6087133294648890399", "chart": "5870930636742595124",
    "calculator": "4958903389523018769", "welcome": "6309917577619445523",
    "user": "5870994129244131212", "id": "5341715473882955310",
    "admin": "6089003761496232797", "status": "5413566144986503832",
    "warning": "5411225014148014586", "online": "5416081784641168838",
    "pointer": "5416117059207572332", "transaction": "6086778246882399112",
    "error": "5210952531676504517", "escrow": "6089140105233044310",
    # "pay" and "wait" were not in your original sample, so they stay plain emoji.
    "pay": "", "wait": "",
}

# ---------------- Styled unicode text (same trick as your sample) ----------------
def style(text: str) -> str:
    out = []
    for ch in text:
        if 'A' <= ch <= 'Z':
            out.append(chr(0x1D608 + (ord(ch) - ord('A'))))
        elif 'a' <= ch <= 'z':
            out.append(chr(0x1D622 + (ord(ch) - ord('a'))))
        elif '0' <= ch <= '9':
            out.append(chr(0x1D7E2 + (ord(ch) - ord('0'))))
        else:
            out.append(ch)
    return "".join(out)

def u16len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2

def fmt(n: float) -> str:
    return str(int(n)) if n == int(n) else f"{n:.2f}"

# ---------------- Storage ----------------
_lock = threading.Lock()

def load_data():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE) as f:
            d = json.load(f)
    else:
        d = {}
    d.setdefault("owner_id", None)
    d.setdefault("admins", [])
    d.setdefault("upi_id", "vanshx9@ybl")
    d.setdefault("holder_name", "Coding Expert")
    d.setdefault("orders", {})       # order_id -> {amount, status, chat_id, message_id, user_id, created}
    d.setdefault("stats", {"qr_generated": 0, "successful": 0, "total_amount_received": 0.0})
    return d

def save_data(d):
    with _lock:
        with open(DATA_FILE, "w") as f:
            json.dump(d, f)

data = load_data()
pending = {}   # user_id -> {"step": ...}

def is_owner(uid):
    return data["owner_id"] is not None and uid == data["owner_id"]

def is_admin(uid):
    return is_owner(uid) or uid in data["admins"]

# ---------------- Gateway X API helpers ----------------
def gwx_create_order(order_id: str, amount: float):
    r = requests.post(
        f"{GWX_SERVER_URL}/api/order",
        json={"order_id": order_id, "amount": amount},
        headers={"X-API-Key": GWX_API_KEY},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()

def gwx_verify_order(order_id: str):
    r = requests.get(
        f"{GWX_SERVER_URL}/api/verify/{order_id}",
        headers={"X-API-Key": GWX_API_KEY},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()

# ---------------- Message builder (offset/entity helper, same pattern as your sample) ----------------
class Builder:
    def __init__(self):
        self.text = ""
        self.entities = []
        self.offset = 0

    def add(self, piece, emoji_key=None):
        if emoji_key and CUSTOM_ID.get(emoji_key):
            self.entities.append(MessageEntity(
                type=MessageEntity.CUSTOM_EMOJI,
                offset=self.offset, length=u16len(piece),
                custom_emoji_id=CUSTOM_ID[emoji_key]))
        self.text += piece
        self.offset += u16len(piece)
        return self

    def quote(self, start=0):
        self.entities.append(MessageEntity(
            type=MessageEntity.BLOCKQUOTE, offset=start, length=self.offset - start))
        return self

def line(b, front, text, back, end="\n\n"):
    b.add(EMOJI[front], front).add(" " + text + " ").add(EMOJI[back], back).add(end)

from telegram.error import BadRequest

async def safe_reply_text(message, text, entities=None, reply_markup=None):
    try:
        return await message.reply_text(text, entities=entities, reply_markup=reply_markup)
    except BadRequest as e:
        print(f"[safe_reply_text] entity rejected, resending plain: {e}")
        return await message.reply_text(text, reply_markup=reply_markup)

async def safe_edit_text(query, text, reply_markup=None):
    try:
        return await query.edit_message_text(text, reply_markup=reply_markup)
    except BadRequest as e:
        print(f"[safe_edit_text] entity rejected: {e}")
        return await query.edit_message_text(text, reply_markup=reply_markup)

async def safe_reply_photo(message, photo, caption, caption_entities=None):
    try:
        return await message.reply_photo(photo=photo, caption=caption, caption_entities=caption_entities)
    except BadRequest as e:
        print(f"[safe_reply_photo] entity rejected, resending plain: {e}")
        photo.seek(0)
        return await message.reply_photo(photo=photo, caption=caption)

async def safe_send_message(bot, chat_id, text, entities=None):
    try:
        return await bot.send_message(chat_id=chat_id, text=text, entities=entities)
    except BadRequest as e:
        print(f"[safe_send_message] entity rejected, resending plain: {e}")
        return await bot.send_message(chat_id=chat_id, text=text)

async def safe_edit_caption(bot, chat_id, message_id, caption, caption_entities=None):
    try:
        await bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                                        caption=caption, caption_entities=caption_entities)
    except BadRequest as e:
        print(f"[safe_edit_caption] entity rejected, retrying plain: {e}")
        await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=caption)

# ---------------- /start ----------------
async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if data["owner_id"] is None:
        data["owner_id"] = uid
        save_data(data)

    b = Builder()
    line(b, "welcome", style("Welcome To Coding Expert Payments"), "premium")
    b.add(EMOJI["calculator"], "calculator").add(" " + style("Tap below to pay securely"))
    b.quote()

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 " + style("Pay To Coding Expert") + " 💎", callback_data="start_pay")]
    ])
    await safe_reply_text(update.message, b.text, entities=b.entities, reply_markup=kb)

# ---------------- Pay button -> ask amount ----------------
async def pay_button_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    await q.answer()

    if not data["upi_id"]:
        await safe_reply_text(q.message, style("Payments are not set up yet. Please contact the owner."))
        return

    pending[uid] = {"step": "amount"}
    b = Builder()
    line(b, "pay", style("Enter Amount To Pay"), "deal", end="")
    b.quote()
    await safe_reply_text(q.message, b.text, entities=b.entities)

# ---------------- Amount entry -> create order + QR ----------------
async def handle_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    text = (update.message.text or "").strip().replace(",", "")

    try:
        amount = float(text)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(style("Invalid amount. Please enter a number, e.g. 199"))
        return

    del pending[uid]

    order_id = "ORD" + uuid.uuid4().hex[:10].upper()

    try:
        gwx_resp = gwx_create_order(order_id, amount)
    except requests.exceptions.HTTPError as e:
        body = e.response.text[:200] if e.response is not None else ""
        print(f"[order create HTTPError] order_id={order_id} status={e.response.status_code if e.response is not None else '?'} body={body}")
        await update.message.reply_text(
            style("Could not create order.") + f"\nServer said: {body}"
        )
        return
    except Exception as e:
        print(f"[order create error] order_id={order_id} err={e}")
        await update.message.reply_text(style("Could not create order. Try again later.") + f"\n({e})")
        return

    print(f"[order create OK] sent order_id={order_id} amount={amount} -> server response: {gwx_resp}")

    # server's order_id may differ from what we sent, and the amount field may be
    # named "amount" or "pay_amount" depending on the server version
    order_id = gwx_resp.get("order_id", order_id)
    final_amount = gwx_resp.get("amount", gwx_resp.get("pay_amount", amount))

    link = f"upi://pay?pa={data['upi_id']}&pn={(data['holder_name'] or 'Merchant').replace(' ', '%20')}&cu=INR&am={final_amount:.2f}"
    img = qrcode.make(link)
    bio = io.BytesIO()
    img.save(bio, "PNG")
    bio.seek(0)

    # Plain caption under the QR: no emoji at all, just stylish text in a quote box.
    caption_lines = [
        style("Scan & Pay"),
        "",
        f"{style('Amount')} : \u20b9{style(fmt(final_amount))}",
        f"{style('UPI ID')} : {data['upi_id']}",
        f"{style('Holder Name')} : {data['holder_name']}",
        "",
        style("Pay the exact amount shown above."),
        style("Payment will verify automatically."),
        style("Waiting for payment..."),
    ]
    caption_text = "\n".join(caption_lines)
    caption_entities = [MessageEntity(type=MessageEntity.BLOCKQUOTE, offset=0, length=u16len(caption_text))]

    msg = await safe_reply_photo(update.message, bio, caption_text, caption_entities)

    data["orders"][order_id] = {
        "amount": final_amount, "status": "pending",
        "chat_id": chat_id, "message_id": msg.message_id,
        "user_id": uid, "created": time.time(),
    }
    data["stats"]["qr_generated"] += 1
    save_data(data)

    loop = asyncio.get_running_loop()
    threading.Thread(target=watch_order, args=(order_id, ctx.application, loop), daemon=True).start()

# ---------------- Background payment watcher ----------------
def watch_order(order_id, application, loop):
    started = time.time()
    while time.time() - started < ORDER_EXPIRY_SECONDS:
        time.sleep(VERIFY_INTERVAL)
        order = data["orders"].get(order_id)
        if not order or order["status"] != "pending":
            return
        try:
            result = gwx_verify_order(order_id)
        except Exception as e:
            print(f"[verify poll error] order_id={order_id} err={e}")
            continue

        print(f"[verify poll] order_id={order_id} -> {result}")

        if result.get("status") in ("paid", "completed", "success"):
            order["status"] = "paid"
            data["stats"]["successful"] += 1
            data["stats"]["total_amount_received"] += order["amount"]
            save_data(data)

            utr = result.get("utr") or "-"

            b = Builder()
            line(b, "total", style("Payment Received"), "premium")
            line(b, "deal", f"{style('Amount')} : \u20b9{style(fmt(order['amount']))}", "transaction")
            b.add(EMOJI["id"], "id").add(f" {style('UTR')} : {utr}\n\n")
            line(b, "user", style("Thank you for your payment!"), "status", end="")
            b.quote()

            # IMPORTANT: this thread has no asyncio event loop of its own, so any
            # Telegram call (a coroutine) must be handed to the bot's real loop with
            # run_coroutine_threadsafe. Calling application.create_task() directly
            # from a background thread was the earlier bug: it silently never ran.
            async def finish():
                await application.bot.delete_message(chat_id=order["chat_id"], message_id=order["message_id"])
                await safe_send_message(application.bot, order["chat_id"], b.text, b.entities)

            try:
                future = asyncio.run_coroutine_threadsafe(finish(), loop)
                future.result(timeout=15)
                print(f"[payment message sent] order_id={order_id} utr={utr}")
            except Exception as e:
                print(f"[payment message FAILED] order_id={order_id} err={e}")
            return
    order = data["orders"].get(order_id)
    if order and order["status"] == "pending":
        order["status"] = "expired"
        save_data(data)
        print(f"[order expired] order_id={order_id}")

# ---------------- Owner panel ----------------
async def owner_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_owner(uid):
        await update.message.reply_text(style("Only the owner can access this panel."))
        return

    s = data["stats"]
    b = Builder()
    line(b, "admin", style("Owner Panel"), "status")
    line(b, "chart", f"{style('QR Generated')} : {s['qr_generated']}", "total")
    line(b, "total", f"{style('Successful Payments')} : {s['successful']}", "online")
    line(b, "deal", f"{style('Total Amount Received')} : \u20b9{style(fmt(s['total_amount_received']))}", "premium", end="")
    b.quote()

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(style("Set UPI ID"), callback_data="panel_setupi")],
        [InlineKeyboardButton(style("Add Admin"), callback_data="panel_addadmin")],
    ])
    await safe_reply_text(update.message, b.text, entities=b.entities, reply_markup=kb)

async def panel_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not is_owner(uid):
        await safe_edit_text(q, style("Only the owner can do this."))
        return

    if q.data == "panel_setupi":
        pending[uid] = {"step": "owner_upi"}
        await safe_edit_text(q, style("Send the UPI ID to receive payments.") + "\n(example: name@bank)")

    elif q.data == "panel_addadmin":
        pending[uid] = {"step": "admin_id"}
        await safe_edit_text(q, style("Send the Telegram user ID to make admin.") +
                                   "\n" + style("They can get their ID from @userinfobot"))

async def owner_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in pending or "step" not in pending[uid]:
        return
    step = pending[uid]["step"]

    # amount-entry step is handled separately in handle_amount via the group=0 handler ordering below
    if step == "amount":
        return

    text = (update.message.text or "").strip()

    if step == "owner_upi":
        pending[uid]["upi"] = text
        pending[uid]["step"] = "owner_holder"
        await update.message.reply_text(style("Enter the account holder name to show on receipts."))

    elif step == "owner_holder":
        data["upi_id"] = pending[uid]["upi"]
        data["holder_name"] = text
        save_data(data)
        del pending[uid]
        await update.message.reply_text(style("UPI details saved. Payments are now live."))

    elif step == "admin_id":
        if not text.isdigit():
            await update.message.reply_text(style("Invalid ID. Send a numeric Telegram user ID."))
            return
        new_admin = int(text)
        if new_admin not in data["admins"]:
            data["admins"].append(new_admin)
            save_data(data)
        del pending[uid]
        await update.message.reply_text(style(f"User {new_admin} is now an admin."))

# ---------------- Route plain text to the right handler based on pending step ----------------
async def text_router(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    step = pending.get(uid, {}).get("step")
    if step == "amount":
        await handle_amount(update, ctx)
    else:
        await owner_text(update, ctx)

# ---------------- Render needs an open HTTP port ----------------
web = Flask(__name__)

@web.get("/health")
def health():
    return {"status": "ok"}

@web.get("/")
def root():
    return {"status": "bot running"}

def run_flask():
    web.run(host="0.0.0.0", port=PORT)

# ---------------- Wire everything up ----------------
app = ApplicationBuilder().token(BOT_TOKEN).build()
app.add_handler(CommandHandler("start", start_cmd))
app.add_handler(CommandHandler("owner", owner_cmd))
app.add_handler(CallbackQueryHandler(pay_button_cb, pattern="^start_pay$"))
app.add_handler(CallbackQueryHandler(panel_cb, pattern="^panel_"))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))

threading.Thread(target=run_flask, daemon=True).start()
app.run_polling(drop_pending_updates=True, close_loop=False)
