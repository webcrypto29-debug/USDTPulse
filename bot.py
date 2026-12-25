import os
import time
import math
import json
import hmac
import hashlib
import logging
import threading
from urllib.parse import parse_qsl
from flask import Flask, request, jsonify, render_template
from pymongo import MongoClient, ReturnDocument
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "9265810522:AAE_pfB70FNT7a4Kw69dCdk1PPsKbVRL5hE").strip()
MONGO_URI = (os.environ.get("MONGO_URI") or "").strip()
ADMIN_ID = int((os.environ.get("ADMIN_ID") or "5911965767").strip())
WEBAPP_URL = (os.environ.get("WEBAPP_URL") or "https://usdtpulse.onrender.com").strip()
WEBHOOK_SECRET = (os.environ.get("WEBHOOK_SECRET") or "").strip()
DEFAULT_BANNER_URL = (
    os.environ.get("WELCOME_BANNER_URL")
    or "https://images.unsplash.com/photo-1621761191319-c6fb62004040?auto=format&fit=crop&w=1200&q=80"
).strip()

if not MONGO_URI:
    raise RuntimeError("MONGO_URI environment variable is missing.")

mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000, connect=False)
db = mongo_client["usdt_pulse_db"]
users_col = db["users"]
settings_col = db["settings"]
withdrawals_col = db["withdrawals"]

DEFAULT_SETTINGS = {
    "_id": "global",
    "bot_title": "USDT Pulse",
    "token_symbol": "USDT",
    "joining_bonus": 10.0,
    "reward_per_cycle": 5.0,
    "cycle_hours": 2.0,
    "min_withdraw": 10.0,
    "min_referrals": 3,
    "ref_bonus": 1.0,
    "withdraw_unlock_date": "2027-01-05",
    "required_channel": "",
    "banner_url": DEFAULT_BANNER_URL,
    "tasks": [
        {"task_id": "tg_channel", "title": "Join Official Channel", "reward": 2.0, "url": "https://t.me/USDTPulse_bot"},
        {"task_id": "share_bot", "title": "Share with 1 Friend", "reward": 1.5, "url": "https://t.me/USDTPulse_bot"},
        {"task_id": "trust_setup", "title": "Check Trust Wallet Guide", "reward": 1.0, "url": "https://trustwallet.com"},
    ],
}


def get_settings():
    doc = settings_col.find_one({"_id": "global"})
    if not doc:
        settings_col.update_one(
            {"_id": "global"},
            {"$setOnInsert": dict(DEFAULT_SETTINGS)},
            upsert=True,
        )
        doc = settings_col.find_one({"_id": "global"}) or dict(DEFAULT_SETTINGS)
    merged = dict(DEFAULT_SETTINGS)
    merged.update(doc)
    return merged


def update_settings(patch: dict):
    clean_patch = {k: v for k, v in patch.items() if k != "_id"}
    settings_col.update_one(
        {"_id": "global"},
        {"$set": clean_patch, "$setOnInsert": {"_id": "global"}},
        upsert=True,
    )
    return get_settings()


def get_today_ist():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))


def is_withdraw_date_open(s: dict) -> bool:
    unlock_date = (s.get("withdraw_unlock_date") or "").strip()
    if not unlock_date or unlock_date.lower() == "open":
        return True
    return get_today_ist() >= unlock_date


def get_required_task_ids(s: dict) -> set[str]:
    return {str(t["task_id"]) for t in (s.get("tasks") or []) if t.get("task_id")}


def is_user_channel_verified(tg_id: int, s: dict) -> bool:
    channel = (s.get("required_channel") or "").strip()
    if not channel:
        return True
    try:
        member = bot.get_chat_member(channel, int(tg_id))
        return getattr(member, "status", "") in ("member", "administrator", "creator")
    except Exception as exc:
        print("CHANNEL_CHECK_ERR:", repr(exc), flush=True)
        return False


def is_referral_qualified(friend_doc: dict, s: dict) -> bool:
    req_ids = get_required_task_ids(s)
    done_ids = {str(x) for x in (friend_doc.get("completed_tasks") or [])}
    tasks_ok = req_ids.issubset(done_ids) if req_ids else True
    return tasks_ok and is_user_channel_verified(int(friend_doc["tg_id"]), s)


def sync_referrer_qualification(friend_tg_id: int):
    friend_tg_id = int(friend_tg_id)
    friend = users_col.find_one({"tg_id": friend_tg_id})
    if not friend:
        return False
    referrer_id = friend.get("referrer_id")
    if not referrer_id or int(referrer_id) == friend_tg_id:
        return False
    if friend.get("referral_qualified") is True:
        return True

    s = get_settings()
    if not is_referral_qualified(friend, s):
        return False

    claimed = users_col.find_one_and_update(
        {"tg_id": friend_tg_id, "referrer_id": int(referrer_id), "referral_qualified": {"$ne": True}},
        {"$set": {"referral_qualified": True, "referral_qualified_at": int(time.time())}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        return False

    ref_bonus = float(s.get("ref_bonus", 1.0))
    users_col.update_one(
        {"tg_id": int(referrer_id)},
        {
            "$inc": {
                "referrals_count": 1,
                "balance": ref_bonus,
                "earnings.referrals": ref_bonus,
            }
        },
    )
    return True


def normalize_earnings(user: dict, joining_bonus: float) -> dict:
    raw = user.get("earnings") or {}
    has_any = any(k in raw for k in ("joining", "mining", "tasks", "referrals"))
    if not has_any:
        bal = float(user.get("balance", 0.0))
        return {
            "joining": min(bal, float(joining_bonus)),
            "mining": 0.0,
            "tasks": 0.0,
            "referrals": 0.0,
        }
    return {
        "joining": float(raw.get("joining", 0.0)),
        "mining": float(raw.get("mining", 0.0)),
        "tasks": float(raw.get("tasks", 0.0)),
        "referrals": float(raw.get("referrals", 0.0)),
    }


def ensure_user(tg_id: int, username: str = "", first_name: str = "", referrer_id: int | None = None):
    tg_id = int(tg_id)
    existing = users_col.find_one({"tg_id": tg_id})
    if existing:
        updates = {}
        if username and existing.get("username") != username:
            updates["username"] = username
        if first_name and existing.get("first_name") != first_name:
            updates["first_name"] = first_name
        if updates:
            users_col.update_one({"tg_id": tg_id}, {"$set": updates})
            existing.update(updates)
        return existing

    s = get_settings()
    joining_bonus = float(s.get("joining_bonus", 10.0))

    valid_ref = None
    if referrer_id and int(referrer_id) != tg_id and users_col.find_one({"tg_id": int(referrer_id)}):
        valid_ref = int(referrer_id)

    doc = {
        "tg_id": tg_id,
        "username": username or "",
        "first_name": first_name or "Miner",
        "balance": joining_bonus,
        "earnings": {
            "joining": joining_bonus,
            "mining": 0.0,
            "tasks": 0.0,
            "referrals": 0.0,
        },
        "wallet_address": "",
        "referrer_id": valid_ref,
        "referral_qualified": False,
        "referrals_count": 0,
        "completed_tasks": [],
        "mining_started_at": None,
        "mining_ends_at": None,
        "created_at": int(time.time()),
    }
    users_col.update_one({"tg_id": tg_id}, {"$setOnInsert": doc}, upsert=True)
    return users_col.find_one({"tg_id": tg_id}) or doc


def get_webapp_url():
    url = (os.environ.get("WEBAPP_URL") or WEBAPP_URL or "").strip()
    if url.startswith("https://"):
        return url
    return "https://usdtpulse.onrender.com"


def build_mining_state(user: dict, s: dict):
    now = int(time.time())
    duration_sec = int(float(s["cycle_hours"]) * 3600)
    reward = float(s["reward_per_cycle"])
    ends_at = user.get("mining_ends_at")

    if not ends_at:
        status = "idle"
        remaining_sec = duration_sec
    elif now < int(ends_at):
        status = "mining"
        remaining_sec = int(ends_at) - now
    else:
        status = "claimable"
        remaining_sec = 0

    return {
        "status": status,
        "remaining_sec": remaining_sec,
        "duration_sec": duration_sec,
        "reward": reward,
    }


def verify_telegram_webapp_init_data(init_data: str, bot_token: str, max_age_sec: int = 86400) -> dict | None:
    if not init_data:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    auth_date = int(pairs.get("auth_date", "0") or 0)
    if auth_date and (int(time.time()) - auth_date) > max_age_sec:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        return None

    user_raw = pairs.get("user")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except Exception:
        return None


bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__, template_folder="templates")
app.logger.setLevel(logging.INFO)


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


def send_admin_withdrawal_alert(wd_doc: dict, user_doc: dict, s: dict):
    sym = s["token_symbol"]
    uname = f"@{user_doc.get('username')}" if user_doc.get("username") else "N/A"
    text = (
        f"<b>New Manual Withdrawal Request</b>\n"
        f"ID: <code>{wd_doc['wd_id']}</code>\n"
        f"User: {user_doc.get('first_name', 'User')} ({uname}) — <code>{user_doc['tg_id']}</code>\n"
        f"Verified Referrals: {user_doc.get('referrals_count', 0)}/{s['min_referrals']}\n"
        f"Amount: <b>{wd_doc['amount']:.4f} {sym}</b>\n"
        f"Trust Wallet: <code>{wd_doc['wallet_address']}</code>"
    )
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("Approve", callback_data=f"wd_approve:{wd_doc['wd_id']}"),
        InlineKeyboardButton("Reject & Refund", callback_data=f"wd_reject:{wd_doc['wd_id']}"),
    )
    try:
        bot.send_message(ADMIN_ID, text, reply_markup=kb)
    except Exception as exc:
        print("ADMIN_ALERT_ERR:", repr(exc), flush=True)
        app.logger.exception("Admin alert failed: %s", exc)


@bot.message_handler(commands=["start"])
@bot.message_handler(func=lambda m: bool(m.text and m.text.strip().startswith("/start")))
def handle_start(message):
    print(
        "HANDLE_START:",
        getattr(message.from_user, "id", None),
        "chat=",
        getattr(message.chat, "id", None),
        "text=",
        repr(message.text),
        flush=True,
    )
    try:
        parts = (message.text or "").split(maxsplit=1)
        ref_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        ensure_user(
            tg_id=message.from_user.id,
            username=message.from_user.username or "",
            first_name=message.from_user.first_name or "Miner",
            referrer_id=ref_id,
        )
        s = get_settings()
        sym = s["token_symbol"]
        req_channel = (s.get("required_channel") or "").strip()
        channel_line = f"• Mandatory Channel: <b>{req_channel}</b>\n" if req_channel else ""
        caption = (
            f"<b>Welcome to {s['bot_title']}</b>\n\n"
            f"• Joining Bonus: <b>+{s['joining_bonus']} {sym}</b>\n"
            f"• Cycle: <b>{s['cycle_hours']}h</b> → <b>{s['reward_per_cycle']} {sym}</b>\n"
            f"• Verified Referral Bonus: <b>+{s['ref_bonus']} {sym}</b> (counted only after 100% tasks)\n"
            f"{channel_line}"
            f"• Manual payout: Min <b>{s['min_withdraw']} {sym}</b>, <b>{s['min_referrals']}</b> verified referrals, "
            f"unlocks <b>{s['withdraw_unlock_date']}</b>"
        )
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("Start Mining", web_app=WebAppInfo(url=get_webapp_url())))

        banner = (s.get("banner_url") or "").strip()
        if banner.startswith("https://"):
            try:
                bot.send_photo(message.chat.id, banner, caption=caption, reply_markup=kb)
                return
            except Exception as photo_err:
                print("SEND_PHOTO_ERR:", repr(photo_err), flush=True)
                app.logger.exception("send_photo failed, falling back to text: %s", photo_err)

        bot.send_message(message.chat.id, caption, reply_markup=kb)
    except Exception as exc:
        print("HANDLE_START_ERR:", repr(exc), flush=True)
        app.logger.exception("handle_start crashed: %s", exc)
        try:
            bot.send_message(message.chat.id, "USDT Pulse is live. Open it from the Menu button.")
        except Exception:
            pass


@bot.message_handler(commands=["admin"])
def handle_admin(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "Admin access only.")
        return
    s = get_settings()
    pending_count = withdrawals_col.count_documents({"status": "pending"})
    text = (
        f"<b>{s['bot_title']} Admin Control</b>\n"
        f"• Joining Bonus: <b>{s['joining_bonus']} {s['token_symbol']}</b>\n"
        f"• Reward / Cycle: <b>{s['reward_per_cycle']} {s['token_symbol']}</b>\n"
        f"• Cycle Duration: <b>{s['cycle_hours']} hrs</b>\n"
        f"• Min Withdraw: <b>{s['min_withdraw']} {s['token_symbol']}</b>\n"
        f"• Min Verified Referrals: <b>{s['min_referrals']}</b>\n"
        f"• Ref Bonus: <b>{s['ref_bonus']} {s['token_symbol']}</b>\n"
        f"• Required Channel: <b>{s.get('required_channel') or 'None'}</b>\n"
        f"• Withdraw Unlock Date: <b>{s['withdraw_unlock_date']}</b>\n"
        f"• Pending Withdrawals: <b>{pending_count}</b>\n\n"
        f"Commands:\n"
        f"<code>/set_reward 5</code>\n"
        f"<code>/set_cycle 2</code>\n"
        f"<code>/set_min_wd 10</code>\n"
        f"<code>/set_refs 3</code>\n"
        f"<code>/set_channel @YourChannel</code> (या <code>none</code>)\n"
        f"<code>/set_wd_date 2027-01-10</code> (या <code>open</code>)\n"
        f"<code>/set_banner https://...</code>"
    )
    bot.reply_to(message, text)


def _parse_single_num(message, cast_fn, usage):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, f"Usage: <code>{usage}</code>")
        return None
    try:
        return cast_fn(parts[1].strip())
    except ValueError:
        bot.reply_to(message, "Invalid number.")
        return None


@bot.message_handler(commands=["set_reward"])
def cmd_set_reward(message):
    if not is_admin(message.from_user.id):
        return
    val = _parse_single_num(message, float, "/set_reward 5")
    if val is None or val <= 0:
        return
    s = update_settings({"reward_per_cycle": val})
    bot.reply_to(message, f"Reward per cycle updated to <b>{s['reward_per_cycle']} {s['token_symbol']}</b>.")


@bot.message_handler(commands=["set_cycle"])
def cmd_set_cycle(message):
    if not is_admin(message.from_user.id):
        return
    val = _parse_single_num(message, float, "/set_cycle 2")
    if val is None or val <= 0:
        return
    s = update_settings({"cycle_hours": val})
    bot.reply_to(message, f"Mining cycle updated to <b>{s['cycle_hours']} hours</b>.")


@bot.message_handler(commands=["set_min_wd"])
def cmd_set_min_wd(message):
    if not is_admin(message.from_user.id):
        return
    val = _parse_single_num(message, float, "/set_min_wd 10")
    if val is None or val <= 0:
        return
    s = update_settings({"min_withdraw": val})
    bot.reply_to(message, f"Minimum withdrawal updated to <b>{s['min_withdraw']} {s['token_symbol']}</b>.")


@bot.message_handler(commands=["set_refs"])
def cmd_set_refs(message):
    if not is_admin(message.from_user.id):
        return
    val = _parse_single_num(message, int, "/set_refs 3")
    if val is None or val < 0:
        return
    s = update_settings({"min_referrals": val})
    bot.reply_to(message, f"Required verified referrals updated to <b>{s['min_referrals']}</b>.")


@bot.message_handler(commands=["set_channel"])
def cmd_set_channel(message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/set_channel @ChannelUsername</code> या <code>/set_channel none</code>")
        return
    val = parts[1].strip()
    channel = "" if val.lower() in ("none", "off", "-") else val
    update_settings({"required_channel": channel})
    bot.reply_to(message, f"Required channel updated to <b>{channel or 'None'}</b>.")


@bot.message_handler(commands=["set_wd_date"])
def cmd_set_wd_date(message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(message, "Usage: <code>/set_wd_date 2027-01-10</code> या <code>/set_wd_date open</code>")
        return
    val = parts[1].strip()
    s = update_settings({"withdraw_unlock_date": val})
    bot.reply_to(message, f"Withdrawal unlock date updated to <b>{s['withdraw_unlock_date']}</b>.")


@bot.message_handler(commands=["set_banner"])
def cmd_set_banner(message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().startswith("https://"):
        bot.reply_to(message, "Usage: <code>/set_banner https://direct-image-url</code>")
        return
    update_settings({"banner_url": parts[1].strip()})
    bot.reply_to(message, "Welcome banner URL updated.")


@bot.callback_query_handler(func=lambda call: call.data.startswith(("wd_approve:", "wd_reject:")))
def handle_wd_callback(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
        return

    action, wd_id = call.data.split(":", 1)
    wd = withdrawals_col.find_one({"wd_id": wd_id})
    if not wd:
        bot.answer_callback_query(call.id, "Request not found", show_alert=True)
        return
    if wd.get("status") != "pending":
        bot.answer_callback_query(call.id, f"Already {wd['status']}", show_alert=True)
        return

    s = get_settings()
    sym = s["token_symbol"]

    if action == "wd_approve":
        withdrawals_col.update_one(
            {"wd_id": wd_id, "status": "pending"},
            {"$set": {"status": "approved", "reviewed_at": int(time.time())}},
        )
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=call.message.html_text + "\n\n<b>APPROVED</b> by admin.",
        )
        try:
            bot.send_message(
                wd["tg_id"],
                f"Your withdrawal of <b>{wd['amount']:.4f} {sym}</b> to <code>{wd['wallet_address']}</code> has been <b>APPROVED</b>.",
            )
        except Exception:
            pass
        bot.answer_callback_query(call.id, "Approved")
    else:
        withdrawals_col.update_one(
            {"wd_id": wd_id, "status": "pending"},
            {"$set": {"status": "rejected", "reviewed_at": int(time.time())}},
        )
        users_col.update_one({"tg_id": wd["tg_id"]}, {"$inc": {"balance": float(wd["amount"])}})
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=call.message.html_text + "\n\n<b>REJECTED &amp; REFUNDED</b>.",
        )
        try:
            bot.send_message(
                wd["tg_id"],
                f"Your withdrawal of <b>{wd['amount']:.4f} {sym}</b> was <b>REJECTED</b> and refunded to your balance.",
            )
        except Exception:
            pass
        bot.answer_callback_query(call.id, "Rejected & refunded")


@app.route("/")
@app.route("/health")
def index():
    if request.path == "/health":
        return jsonify({"status": "ok"}), 200
    s = get_settings()
    return render_template("index.html", token_symbol=s["token_symbol"], bot_title=s["bot_title"])


@app.route("/api/state", methods=["POST"])
def api_state():
    data = request.get_json(silent=True) or {}
    tg_id = data.get("tg_id")
    if not tg_id:
        return jsonify({"error": "tg_id required"}), 400
    tg_id = int(tg_id)
    user = ensure_user(tg_id, data.get("username", ""), data.get("first_name", ""))
    sync_referrer_qualification(tg_id)
    user = users_col.find_one({"tg_id": tg_id}) or user
    s = get_settings()

    bot_username = "USDTPulse_bot"
    try:
        me = bot.get_me()
        if me and me.username:
            bot_username = me.username
    except Exception:
        pass

    req_ids = get_required_task_ids(s)
    req_count = len(req_ids)
    friends_cursor = users_col.find(
        {"referrer_id": tg_id},
        {"_id": 0, "tg_id": 1, "first_name": 1, "username": 1, "completed_tasks": 1, "referral_qualified": 1},
    ).limit(25)

    invited_friends = []
    for f in friends_cursor:
        done_ids = {str(x) for x in (f.get("completed_tasks") or [])}
        qualified = bool(f.get("referral_qualified")) or (req_ids.issubset(done_ids) if req_ids else True)
        invited_friends.append({
            "tg_id": f.get("tg_id"),
            "first_name": f.get("first_name", "Miner"),
            "username": f.get("username", ""),
            "completed_tasks_count": len(done_ids),
            "required_tasks_count": req_count,
            "qualified": qualified,
        })

    refs_count = int(user.get("referrals_count", 0))
    min_refs = int(s.get("min_referrals", 3))
    date_open = is_withdraw_date_open(s)
    withdraw_unlocked = date_open and (refs_count >= min_refs)

    wds = list(withdrawals_col.find({"tg_id": tg_id}, {"_id": 0}).sort("created_at", -1).limit(10))
    return jsonify({
        "tg_id": tg_id,
        "bot_username": bot_username,
        "token_symbol": s["token_symbol"],
        "balance": float(user.get("balance", 0.0)),
        "earnings": normalize_earnings(user, float(s.get("joining_bonus", 10.0))),
        "wallet_address": user.get("wallet_address", ""),
        "referrals_count": refs_count,
        "invited_friends": invited_friends,
        "completed_tasks": user.get("completed_tasks", []),
        "tasks": s.get("tasks", []),
        "mining": build_mining_state(user, s),
        "withdrawals": wds,
        "withdraw_unlocked": withdraw_unlocked,
        "rules": {
            "joining_bonus": float(s.get("joining_bonus", 10.0)),
            "min_withdraw": float(s["min_withdraw"]),
            "min_referrals": min_refs,
            "ref_bonus": float(s["ref_bonus"]),
            "required_channel": (s.get("required_channel") or "").strip(),
            "required_tasks_count": req_count,
            "withdraw_unlock_date": (s.get("withdraw_unlock_date") or "").strip(),
        },
    })


@app.route("/api/mine/start", methods=["POST"])
def api_mine_start():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify({"error": "tg_id required"}), 400
    user = ensure_user(tg_id)
    s = get_settings()
    now = int(time.time())
    if user.get("mining_ends_at") and now < int(user["mining_ends_at"]):
        return jsonify({"error": "Mining cycle already active"}), 400
    ends_at = now + int(float(s["cycle_hours"]) * 3600)
    users_col.update_one({"tg_id": tg_id}, {"$set": {"mining_started_at": now, "mining_ends_at": ends_at}})
    return jsonify({"ok": True, "ends_at": ends_at})


@app.route("/api/mine/claim", methods=["POST"])
def api_mine_claim():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify({"error": "tg_id required"}), 400
    ensure_user(tg_id)
    s = get_settings()
    now = int(time.time())
    reward = float(s["reward_per_cycle"])
    updated = users_col.find_one_and_update(
        {"tg_id": tg_id, "mining_ends_at": {"$lte": now, "$ne": None}},
        {
            "$inc": {"balance": reward, "earnings.mining": reward},
            "$set": {"mining_started_at": None, "mining_ends_at": None},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return jsonify({"error": "Nothing to claim yet"}), 400
    return jsonify({"ok": True, "reward": reward, "balance": float(updated["balance"])})


@app.route("/api/task/claim", methods=["POST"])
def api_task_claim():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    task_id = (data.get("task_id") or "").strip()
    if not tg_id or not task_id:
        return jsonify({"error": "Missing parameters"}), 400

    s = get_settings()
    task = next((t for t in s.get("tasks", []) if t["task_id"] == task_id), None)
    if not task:
        return jsonify({"error": "Task not found"}), 404

    if (s.get("required_channel") or "").strip() and not is_user_channel_verified(tg_id, s):
        return jsonify({"error": f"Join {s['required_channel']} first to verify tasks."}), 400

    ensure_user(tg_id)
    reward = float(task["reward"])
    updated = users_col.find_one_and_update(
        {"tg_id": tg_id, "completed_tasks": {"$ne": task_id}},
        {"$addToSet": {"completed_tasks": task_id}, "$inc": {"balance": reward, "earnings.tasks": reward}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return jsonify({"error": "Task already claimed"}), 400

    qualified_now = sync_referrer_qualification(tg_id)
    return jsonify({
        "ok": True,
        "reward": reward,
        "balance": float(updated["balance"]),
        "referral_qualified_now": qualified_now,
    })


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    wallet = (data.get("wallet_address") or "").strip()
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid amount"}), 400

    if not math.isfinite(amount) or amount <= 0:
        return jsonify({"error": "Invalid amount"}), 400
    if not tg_id or len(wallet) < 10:
        return jsonify({"error": "Enter a valid Trust Wallet address"}), 400

    user = ensure_user(tg_id)
    s = get_settings()

    if not is_withdraw_date_open(s):
        return jsonify({"error": f"Withdrawals open on {s.get('withdraw_unlock_date')}"}), 400
    if amount < float(s["min_withdraw"]):
        return jsonify({"error": f"Minimum withdrawal is {s['min_withdraw']} {s['token_symbol']}"}), 400
    if int(user.get("referrals_count", 0)) < int(s["min_referrals"]):
        return jsonify({"error": f"At least {s['min_referrals']} verified referrals required"}), 400

    debited = users_col.find_one_and_update(
        {"tg_id": tg_id, "balance": {"$gte": amount}},
        {"$inc": {"balance": -amount}, "$set": {"wallet_address": wallet}},
        return_document=ReturnDocument.AFTER,
    )
    if not debited:
        return jsonify({"error": "Insufficient balance"}), 400

    wd_id = f"WD{int(time.time())}{tg_id % 1000}"
    wd_doc = {
        "wd_id": wd_id,
        "tg_id": tg_id,
        "wallet_address": wallet,
        "amount": amount,
        "status": "pending",
        "created_at": int(time.time()),
    }
    withdrawals_col.insert_one(wd_doc)
    threading.Thread(target=send_admin_withdrawal_alert, args=(wd_doc, debited, s), daemon=True).start()
    return jsonify({"ok": True, "wd_id": wd_id})


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def telegram_webhook():
    if WEBHOOK_SECRET:
        token_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(token_hdr, WEBHOOK_SECRET):
            return "Forbidden", 403
    try:
        raw = request.get_data().decode("utf-8", errors="replace")
        print("WEBHOOK_RAW:", raw[:400], flush=True)
        update = telebot.types.Update.de_json(raw)
        if update and update.message and (update.message.text or "").strip().startswith("/start"):
            handle_start(update.message)
        else:
            bot.process_new_updates([update])
    except Exception as exc:
        print("WEBHOOK_ERR:", repr(exc), flush=True)
        app.logger.exception("Webhook processing failed: %s", exc)
    return "OK", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
