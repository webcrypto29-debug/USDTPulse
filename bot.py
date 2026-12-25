import os
import time
from datetime import datetime, timezone
from bson import ObjectId
from flask import Flask, request, jsonify, render_template
from pymongo import MongoClient
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9265810522:AAE_pfB70FNT7a4Kw69dCdk1PPsKbVRL5hE")
MONGO_URI = os.environ.get("MONGO_URI", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://example.com")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "5911965767"))

DEFAULT_SETTINGS = {
    "_id": "global",
    "bot_title": "USDT Pulse",
    "token_symbol": "USDT",
    "mining_duration_sec": 7200,          # 2 hours
    "mining_reward": 5.0,                 # per cycle
    "min_referrals_withdraw": 3,
    "min_withdraw_amount": 10.0,
    "referral_bonus": 1.0,
    "welcome_image_url": "https://cryptologos.cc/logos/tether-usdt-logo.png",
}

app = Flask(__name__)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

client = MongoClient(MONGO_URI) if MONGO_URI else None
db = client["mining_bot"] if client is not None else None
users_col = db["users"] if db is not None else None
mining_col = db["mining_state"] if db is not None else None
tasks_col = db["tasks"] if db is not None else None
withdrawals_col = db["withdrawals"] if db is not None else None
settings_col = db["app_settings"] if db is not None else None


def get_settings():
    if settings_col is None:
        return dict(DEFAULT_SETTINGS)
    doc = settings_col.find_one({"_id": "global"})
    if not doc:
        settings_col.insert_one(dict(DEFAULT_SETTINGS))
        return dict(DEFAULT_SETTINGS)
    merged = dict(DEFAULT_SETTINGS)
    merged.update(doc)
    return merged


def is_admin(user_id):
    return int(user_id) == ADMIN_CHAT_ID


def seed_default_tasks():
    if tasks_col is None:
        return
    if tasks_col.count_documents({}) == 0:
        tasks_col.insert_many([
            {"task_id": "tg_join", "title": "Join Official Channel", "reward": 2.0, "url": "https://t.me/", "type": "tg"},
            {"task_id": "yt_sub", "title": "Subscribe on YouTube", "reward": 2.0, "url": "https://youtube.com/", "type": "yt"},
            {"task_id": "x_follow", "title": "Follow on X (Twitter)", "reward": 2.0, "url": "https://x.com/", "type": "x"},
        ])


def get_or_create_user(tg_id, username="", first_name="", referrer_id=None):
    tg_id = int(tg_id)
    settings = get_settings()
    user = users_col.find_one({"tg_id": tg_id})
    if not user:
        ref_id = int(referrer_id) if referrer_id and str(referrer_id).isdigit() and int(referrer_id) != tg_id else None
        user = {
            "tg_id": tg_id,
            "username": username or "",
            "first_name": first_name or "",
            "balance": 0.0,
            "wallet_address": "",
            "referrals_count": 0,
            "referred_by": ref_id,
            "completed_tasks": [],
            "created_at": datetime.now(timezone.utc),
        }
        users_col.insert_one(user)
        if ref_id and users_col.find_one({"tg_id": ref_id}):
            bonus = float(settings.get("referral_bonus", 1.0))
            users_col.update_one({"tg_id": ref_id}, {"$inc": {"referrals_count": 1, "balance": bonus}})
    if not mining_col.find_one({"tg_id": tg_id}):
        mining_col.insert_one({"tg_id": tg_id, "status": "idle", "started_at": 0, "ends_at": 0})
    return users_col.find_one({"tg_id": tg_id})


@bot.message_handler(commands=["start"])
def handle_start(message):
    parts = message.text.split()
    ref_id = parts[1] if len(parts) > 1 else None
    u = message.from_user
    if users_col is not None:
        get_or_create_user(u.id, u.username, u.first_name, ref_id)

    s = get_settings()
    current_webapp_url = os.environ.get("WEBAPP_URL") or WEBAPP_URL
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Start Mining", web_app=WebAppInfo(url=current_webapp_url)))

    caption = (
        f"<b>{s['bot_title']}</b>\n\n"
        f"Mine <b>{s['token_symbol']}</b> inside the web app, complete tasks, "
        f"invite friends, and withdraw directly to your <b>Trust Wallet</b>."
    )
    try:
        bot.send_photo(message.chat.id, s["welcome_image_url"], caption=caption, reply_markup=kb)
    except Exception:
        bot.send_message(message.chat.id, caption, reply_markup=kb)


@bot.message_handler(commands=["admin"])
def handle_admin(message):
    if not is_admin(message.from_user.id):
        return
    s = get_settings()
    active_webapp = os.environ.get("WEBAPP_URL") or WEBAPP_URL
    bot.send_message(
        message.chat.id,
        f"<b>Admin Panel — {s['bot_title']}</b>\n\n"
        f"• Token: <b>{s['token_symbol']}</b>\n"
        f"• Mining Cycle: <b>{int(s['mining_duration_sec']) // 3600}h</b>\n"
        f"• Mining Reward: <b>{s['mining_reward']}</b>\n"
        f"• Referral Bonus: <b>{s['referral_bonus']}</b>\n"
        f"• Min Referrals: <b>{s['min_referrals_withdraw']}</b>\n"
        f"• Min Withdraw: <b>{s['min_withdraw_amount']}</b>\n"
        f"• WebApp URL: <code>{active_webapp}</code>\n\n"
        "Commands:\n"
        "<code>/set_reward 10</code>\n"
        "<code>/set_min_wd 25</code>\n"
        "<code>/set_refs 3</code>\n"
        "<code>/set_cycle 2</code>\n"
        "<code>/set_ref_bonus 2</code>\n"
        "<code>/set_symbol USDT</code>",
    )


@bot.message_handler(commands=["set_reward"])
def cmd_set_reward(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        val = float(message.text.split()[1])
        settings_col.update_one({"_id": "global"}, {"$set": {"mining_reward": val}}, upsert=True)
        bot.reply_to(message, f"Mining reward updated to <b>{val}</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_reward 10</code>")


@bot.message_handler(commands=["set_min_wd"])
def cmd_set_min_wd(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        val = float(message.text.split()[1])
        settings_col.update_one({"_id": "global"}, {"$set": {"min_withdraw_amount": val}}, upsert=True)
        bot.reply_to(message, f"Min withdraw updated to <b>{val}</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_min_wd 25</code>")


@bot.message_handler(commands=["set_refs"])
def cmd_set_refs(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        val = int(message.text.split()[1])
        settings_col.update_one({"_id": "global"}, {"$set": {"min_referrals_withdraw": val}}, upsert=True)
        bot.reply_to(message, f"Min referrals updated to <b>{val}</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_refs 3</code>")


@bot.message_handler(commands=["set_cycle"])
def cmd_set_cycle(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        hours = float(message.text.split()[1])
        sec = max(60, int(hours * 3600))
        settings_col.update_one({"_id": "global"}, {"$set": {"mining_duration_sec": sec}}, upsert=True)
        bot.reply_to(message, f"Mining cycle updated to <b>{hours}h</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_cycle 2</code>")


@bot.message_handler(commands=["set_ref_bonus"])
def cmd_set_ref_bonus(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        val = float(message.text.split()[1])
        settings_col.update_one({"_id": "global"}, {"$set": {"referral_bonus": val}}, upsert=True)
        bot.reply_to(message, f"Referral bonus updated to <b>{val}</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_ref_bonus 2</code>")


@bot.message_handler(commands=["set_symbol"])
def cmd_set_symbol(message):
    if not is_admin(message.from_user.id) or settings_col is None:
        return
    try:
        sym = message.text.split()[1].strip().upper()
        settings_col.update_one({"_id": "global"}, {"$set": {"token_symbol": sym}}, upsert=True)
        bot.reply_to(message, f"Token symbol updated to <b>{sym}</b>")
    except Exception:
        bot.reply_to(message, "Usage: <code>/set_symbol USDT</code>")


@bot.callback_query_handler(func=lambda call: call.data.startswith(("wd_app:", "wd_rej:")))
def handle_withdraw_callback(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Not authorized", show_alert=True)
        return
    action, wd_id = call.data.split(":", 1)
    wd = withdrawals_col.find_one({"_id": ObjectId(wd_id)})
    if not wd or wd["status"] != "pending":
        bot.answer_callback_query(call.id, "Already processed")
        return

    s = get_settings()
    new_status = "approved" if action == "wd_app" else "rejected"
    withdrawals_col.update_one({"_id": wd["_id"]}, {"$set": {"status": new_status, "updated_at": datetime.now(timezone.utc)}})
    if new_status == "rejected":
        users_col.update_one({"tg_id": wd["tg_id"]}, {"$inc": {"balance": wd["amount"]}})

    bot.edit_message_text(
        f"{call.message.text}\n\nStatus: <b>{new_status.upper()}</b>",
        call.message.chat.id,
        call.message.message_id,
    )
    bot.send_message(wd["tg_id"], f"Your withdrawal of <b>{wd['amount']} {s['token_symbol']}</b> is <b>{new_status}</b>.")
    bot.answer_callback_query(call.id, f"Marked {new_status}")


@app.route("/")
def index():
    s = get_settings()
    return render_template("index.html", token_symbol=s["token_symbol"], bot_title=s["bot_title"])


@app.route("/health")
def health():
    s = get_settings()
    return jsonify({"ok": True, "token": s["token_symbol"]})


@app.route("/api/state", methods=["POST"])
def api_state():
    if users_col is None:
        return jsonify({"error": "MONGO_URI not configured"}), 500
    data = request.get_json(force=True) or {}
    tg_id = data.get("tg_id")
    if not tg_id:
        return jsonify({"error": "tg_id required"}), 400

    s = get_settings()
    user = get_or_create_user(tg_id, data.get("username", ""), data.get("first_name", ""))
    mining = mining_col.find_one({"tg_id": int(tg_id)})
    now = int(time.time())
    remaining = max(0, int(mining["ends_at"]) - now) if mining["status"] == "mining" else 0
    claimable = mining["status"] == "mining" and remaining == 0

    tasks = list(tasks_col.find({}, {"_id": 0}))
    history = list(withdrawals_col.find({"tg_id": int(tg_id)}).sort("created_at", -1).limit(10))
    for h in history:
        h["_id"] = str(h["_id"])
        h["created_at"] = h["created_at"].isoformat() if h.get("created_at") else ""

    return jsonify({
        "token_symbol": s["token_symbol"],
        "bot_title": s["bot_title"],
        "balance": round(float(user["balance"]), 4),
        "wallet_address": user.get("wallet_address", ""),
        "referrals_count": int(user.get("referrals_count", 0)),
        "completed_tasks": user.get("completed_tasks", []),
        "mining": {
            "status": "claimable" if claimable else mining["status"],
            "remaining_sec": remaining,
            "duration_sec": int(s["mining_duration_sec"]),
            "reward": float(s["mining_reward"]),
        },
        "rules": {
            "min_referrals": int(s["min_referrals_withdraw"]),
            "min_withdraw": float(s["min_withdraw_amount"]),
        },
        "tasks": tasks,
        "withdrawals": history,
    })


@app.route("/api/mine/start", methods=["POST"])
def api_mine_start():
    data = request.get_json(force=True) or {}
    tg_id = int(data["tg_id"])
    s = get_settings()
    get_or_create_user(tg_id)
    mining = mining_col.find_one({"tg_id": tg_id})
    now = int(time.time())
    if mining["status"] == "mining" and now < int(mining["ends_at"]):
        return jsonify({"ok": False, "error": "Mining already active"}), 400
    duration = int(s["mining_duration_sec"])
    ends_at = now + duration
    mining_col.update_one({"tg_id": tg_id}, {"$set": {"status": "mining", "started_at": now, "ends_at": ends_at}})
    return jsonify({"ok": True, "ends_at": ends_at, "remaining_sec": duration})


@app.route("/api/mine/claim", methods=["POST"])
def api_mine_claim():
    data = request.get_json(force=True) or {}
    tg_id = int(data["tg_id"])
    s = get_settings()
    mining = mining_col.find_one({"tg_id": tg_id})
    now = int(time.time())
    if not mining or mining["status"] != "mining" or now < int(mining["ends_at"]):
        return jsonify({"ok": False, "error": "Mining not finished yet"}), 400
    reward = float(s["mining_reward"])
    mining_col.update_one({"tg_id": tg_id}, {"$set": {"status": "idle", "started_at": 0, "ends_at": 0}})
    users_col.update_one({"tg_id": tg_id}, {"$inc": {"balance": reward}})
    return jsonify({"ok": True, "reward": reward})


@app.route("/api/task/claim", methods=["POST"])
def api_task_claim():
    data = request.get_json(force=True) or {}
    tg_id = int(data["tg_id"])
    task_id = data.get("task_id", "")
    user = get_or_create_user(tg_id)
    task = tasks_col.find_one({"task_id": task_id})
    if not task:
        return jsonify({"ok": False, "error": "Task not found"}), 404
    if task_id in user.get("completed_tasks", []):
        return jsonify({"ok": False, "error": "Already claimed"}), 400
    users_col.update_one(
        {"tg_id": tg_id},
        {"$addToSet": {"completed_tasks": task_id}, "$inc": {"balance": float(task["reward"])}},
    )
    return jsonify({"ok": True, "reward": float(task["reward"])})


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(force=True) or {}
    tg_id = int(data["tg_id"])
    wallet = (data.get("wallet_address") or "").strip()
    amount = float(data.get("amount") or 0)
    s = get_settings()
    user = get_or_create_user(tg_id)

    min_refs = int(s["min_referrals_withdraw"])
    min_wd = float(s["min_withdraw_amount"])

    if len(wallet) < 20:
        return jsonify({"ok": False, "error": "Enter a valid Trust Wallet address or URL"}), 400
    if user.get("referrals_count", 0) < min_refs:
        return jsonify({"ok": False, "error": f"Need at least {min_refs} referrals"}), 400
    if amount < min_wd or amount > float(user["balance"]):
        return jsonify({"ok": False, "error": f"Amount must be between {min_wd} and your balance"}), 400

    users_col.update_one({"tg_id": tg_id}, {"$set": {"wallet_address": wallet}, "$inc": {"balance": -amount}})
    wd_doc = {
        "tg_id": tg_id,
        "username": user.get("username", ""),
        "wallet_address": wallet,
        "network": "Trust Wallet",
        "amount": amount,
        "status": "pending",
        "created_at": datetime.now(timezone.utc),
    }
    res = withdrawals_col.insert_one(wd_doc)

    if ADMIN_CHAT_ID:
        kb = InlineKeyboardMarkup()
        kb.row(
            InlineKeyboardButton("✅ Approve", callback_data=f"wd_app:{res.inserted_id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"wd_rej:{res.inserted_id}"),
        )
        bot.send_message(
            ADMIN_CHAT_ID,
            f"🔔 <b>New Withdrawal Request</b>\nUser: <code>{tg_id}</code> (@{user.get('username','')})\n"
            f"Amount: <b>{amount} {s['token_symbol']}</b>\nWallet: <code>{wallet}</code>",
            reply_markup=kb,
        )

    return jsonify({"ok": True, "request_id": str(res.inserted_id)})


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def telegram_webhook():
    update = telebot.types.Update.de_json(request.get_data().decode("utf-8"))
    bot.process_new_updates([update])
    return "OK", 200


seed_default_tasks()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
