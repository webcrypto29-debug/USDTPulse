import os
import re
import time
import math
import hmac
import html
import logging
import threading
from flask import Flask, request, jsonify, render_template, make_response
from pymongo import MongoClient, ReturnDocument
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
MONGO_URI = (os.environ.get("MONGO_URI") or "").strip()
ADMIN_ID = int((os.environ.get("ADMIN_ID") or "5911965767").strip())
WEBAPP_URL = (os.environ.get("WEBAPP_URL") or "https://usdtpulse.onrender.com").strip()
WEBHOOK_SECRET = (os.environ.get("WEBHOOK_SECRET") or "").strip()
ADMIN_API_KEY = (os.environ.get("ADMIN_API_KEY") or "").strip()
ADSGRAM_BLOCK_ID = (os.environ.get("ADSGRAM_BLOCK_ID") or "").strip()
MONETAG_ZONE_ID = (os.environ.get("MONETAG_ZONE_ID") or "").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")
if not MONGO_URI:
    raise RuntimeError("MONGO_URI environment variable is missing.")

mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000, connect=False)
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
    "required_channel": "@DropAlertsIn",
    "ad_reward": 0.5,
    "ad_batch_limit": 6,
    "ad_cooldown_sec": 30,
    "ad_batch_cooldown_hours": 2.5,
    "inactive_reminder_hours": 36,
    "tasks": [
        {"task_id": "tg_channel", "title": "Join Official Channel", "reward": 2.0, "url": "https://t.me/DropAlertsIn"},
        {"task_id": "share_bot", "title": "Share with 1 Friend", "reward": 1.5, "url": "https://t.me/USDTPulse_bot"},
        {"task_id": "trust_setup", "title": "Check Trust Wallet Guide", "reward": 1.0, "url": "https://trustwallet.com"},
    ],
}


def normalize_channel_handle(val: str) -> str:
    v = (val or "").strip()
    if not v or v.lower() in ("none", "off", "-"):
        return ""
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if v.lower().startswith(prefix):
            v = v[len(prefix):].split("?")[0].strip("/")
            break
    if v.startswith("+") or v.lower().startswith("joinchat/"):
        return ""
    return v if v.startswith("@") else f"@{v}"


def extract_tg_chat_ref(task: dict) -> str:
    for field in ("channel", "chat_username", "url"):
        raw = (task.get(field) or "").strip()
        if not raw:
            continue
        m = re.match(r"^https?://t\.me/([A-Za-z0-9_]+)$", raw)
        if m:
            handle = m.group(1)
            if not handle.lower().endswith("_bot"):
                return f"@{handle}"
        if raw.startswith("@"):
            return raw
    return ""


def is_user_in_chat(tg_id: int, chat_ref: str) -> bool:
    chat_ref = normalize_channel_handle(chat_ref)
    if not chat_ref:
        return True
    try:
        member = bot.get_chat_member(chat_ref, int(tg_id))
        return getattr(member, "status", "") in ("member", "administrator", "creator")
    except Exception as exc:
        print("TASK_CHAT_CHECK_ERR:", chat_ref, tg_id, repr(exc), flush=True)
        return False


def get_settings():
    try:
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
        merged["required_channel"] = normalize_channel_handle(merged.get("required_channel") or "")
        return merged
    except Exception as exc:
        print("SETTINGS_ERR:", repr(exc), flush=True)
        return dict(DEFAULT_SETTINGS)


def update_settings(patch: dict):
    clean_patch = {k: v for k, v in patch.items() if k != "_id"}
    if "required_channel" in clean_patch:
        clean_patch["required_channel"] = normalize_channel_handle(clean_patch["required_channel"])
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


def is_user_channel_verified(tg_id: int, s: dict) -> tuple[bool, str]:
    channel = normalize_channel_handle(s.get("required_channel") or "")
    if not channel:
        return True, ""
    try:
        member = bot.get_chat_member(channel, int(tg_id))
        ok = getattr(member, "status", "") in ("member", "administrator", "creator")
        return ok, "" if ok else "NOT_MEMBER"
    except Exception as exc:
        err = repr(exc)
        print("CHANNEL_CHECK_ERR:", err, flush=True)
        return False, err


def is_referral_qualified(friend_doc: dict, s: dict) -> bool:
    req_ids = get_required_task_ids(s)
    done_ids = {str(x) for x in (friend_doc.get("completed_tasks") or [])}
    tasks_ok = req_ids.issubset(done_ids) if req_ids else True
    ch_ok, _ = is_user_channel_verified(int(friend_doc["tg_id"]), s)
    return tasks_ok and ch_ok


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
    now = int(time.time())
    try:
        existing = users_col.find_one({"tg_id": tg_id})
        if existing:
            updates = {"last_active_at": now, "inactive_reminded_at": None}
            if username and existing.get("username") != username:
                updates["username"] = username
            if first_name and existing.get("first_name") != first_name:
                updates["first_name"] = first_name
            if (
                not existing.get("referrer_id")
                and referrer_id
                and int(referrer_id) != tg_id
                and users_col.find_one({"tg_id": int(referrer_id)})
            ):
                updates["referrer_id"] = int(referrer_id)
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
            "first_name": first_name or "Player",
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
            "mining_notified_at": None,
            "last_active_at": now,
            "inactive_reminded_at": None,
            "ad_watches_in_batch": 0,
            "ad_last_watch_at": 0,
            "ad_batch_cooldown_until": 0,
            "created_at": now,
        }
        users_col.update_one({"tg_id": tg_id}, {"$setOnInsert": doc}, upsert=True)
        return users_col.find_one({"tg_id": tg_id}) or doc
    except Exception as exc:
        print("ENSURE_USER_ERR:", repr(exc), flush=True)
        return {"tg_id": tg_id, "username": username, "first_name": first_name or "Player", "balance": 0.0}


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


def build_ad_state(user: dict, s: dict):
    now = int(time.time())
    batch_limit = max(1, int(s.get("ad_batch_limit", 6)))
    ad_cooldown = max(5, int(s.get("ad_cooldown_sec", 30)))
    batch_cooldown_hours = float(s.get("ad_batch_cooldown_hours", 2.5))
    ad_reward = float(s.get("ad_reward", 0.5))

    batch_until = int(user.get("ad_batch_cooldown_until") or 0)
    watches = int(user.get("ad_watches_in_batch") or 0)
    last_watch = int(user.get("ad_last_watch_at") or 0)

    if batch_until > now:
        watches = 0
        return {
            "status": "batch_cooldown",
            "watches_in_batch": 0,
            "batch_limit": batch_limit,
            "reward": ad_reward,
            "ad_cooldown_sec": ad_cooldown,
            "remaining_sec": batch_until - now,
            "batch_cooldown_hours": batch_cooldown_hours,
        }

    if batch_until > 0 and batch_until <= now:
        watches = 0

    next_ad_rem = max(0, (last_watch + ad_cooldown) - now) if watches > 0 else 0
    return {
        "status": "ad_cooldown" if next_ad_rem > 0 else "ready",
        "watches_in_batch": watches,
        "batch_limit": batch_limit,
        "reward": ad_reward,
        "ad_cooldown_sec": ad_cooldown,
        "remaining_sec": next_ad_rem,
        "batch_cooldown_hours": batch_cooldown_hours,
    }


bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__, template_folder="templates")
app.logger.setLevel(logging.INFO)


@app.before_request
def handle_cors_preflight():
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Key"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return resp


@app.after_request
def add_cors_headers(response):
    if request.path.startswith("/api/"):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Key"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


def is_admin_request_authorized() -> bool:
    if not ADMIN_API_KEY:
        return False
    provided = (request.headers.get("X-Admin-Key") or "").strip()
    if not provided:
        body = request.get_json(silent=True) or {}
        provided = str(body.get("admin_key") or "").strip()
    return hmac.compare_digest(provided, ADMIN_API_KEY)


def send_admin_withdrawal_alert(wd_doc: dict, user_doc: dict, s: dict):
    sym = html.escape(str(s["token_symbol"]))
    uname = f"@{html.escape(user_doc['username'])}" if user_doc.get("username") else "N/A"
    text = (
        f"<b>New Manual Withdrawal Request</b>\n"
        f"ID: <code>{html.escape(str(wd_doc['wd_id']))}</code>\n"
        f"User: {html.escape(str(user_doc.get('first_name', 'User')))} ({uname}) — <code>{user_doc['tg_id']}</code>\n"
        f"Verified Referrals: {user_doc.get('referrals_count', 0)}/{s['min_referrals']}\n"
        f"Amount: <b>{float(wd_doc['amount']):.4f} {sym}</b>\n"
        f"Trust Wallet: <code>{html.escape(str(wd_doc['wallet_address']))}</code>"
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


def reminder_worker_loop():
    time.sleep(20)
    while True:
        try:
            now = int(time.time())
            s = get_settings()
            sym = html.escape(str(s.get("token_symbol", "USDT")))
            min_wd = float(s.get("min_withdraw", 10.0))
            inactive_sec = int(float(s.get("inactive_reminder_hours", 36)) * 3600)
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton("Open App", web_app=WebAppInfo(url=get_webapp_url())))

            mining_done_users = users_col.find({
                "mining_ends_at": {"$lte": now, "$ne": None},
                "mining_notified_at": {"$in": [None, 0]},
            }).limit(100)
            for u in mining_done_users:
                tg_id = u.get("tg_id")
                if not tg_id:
                    continue
                claimed = users_col.find_one_and_update(
                    {"tg_id": tg_id, "mining_notified_at": {"$in": [None, 0]}},
                    {"$set": {"mining_notified_at": now}},
                )
                if not claimed:
                    continue
                try:
                    bot.send_message(
                        tg_id,
                        f"Your mining cycle is complete! Come back and claim your <b>{sym}</b> rewards now.",
                        reply_markup=kb,
                    )
                except Exception as exc:
                    print("MINE_NOTIFY_ERR:", tg_id, repr(exc), flush=True)

            inactive_cutoff = now - inactive_sec
            inactive_users = users_col.find({
                "last_active_at": {"$lte": inactive_cutoff},
                "inactive_reminded_at": {"$in": [None, 0]},
            }).limit(100)
            for u in inactive_users:
                tg_id = u.get("tg_id")
                if not tg_id:
                    continue
                bal = float(u.get("balance", 0.0))
                needed = max(0.0, min_wd - bal)
                claimed = users_col.find_one_and_update(
                    {"tg_id": tg_id, "inactive_reminded_at": {"$in": [None, 0]}},
                    {"$set": {"inactive_reminded_at": now}},
                )
                if not claimed:
                    continue
                if needed > 0:
                    msg = (
                        f"You still need <b>{needed:.2f} {sym}</b> to reach the minimum withdrawal. "
                        f"Come back and claim your {sym} now!"
                    )
                else:
                    msg = f"Your {sym} balance is ready for withdrawal! Come back and claim your {sym} now!"
                try:
                    bot.send_message(tg_id, msg, reply_markup=kb)
                except Exception as exc:
                    print("INACTIVE_NOTIFY_ERR:", tg_id, repr(exc), flush=True)
        except Exception as exc:
            print("REMINDER_LOOP_ERR:", repr(exc), flush=True)
        time.sleep(60)


threading.Thread(target=reminder_worker_loop, daemon=True).start()


@bot.message_handler(commands=["start"])
@bot.message_handler(func=lambda m: bool(m.text and m.text.strip().startswith("/start")))
def handle_start(message):
    try:
        parts = (message.text or "").split(maxsplit=1)
        ref_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        raw_first = (getattr(message.from_user, "first_name", None) or "").strip()
        raw_username = (getattr(message.from_user, "username", None) or "").strip()
        display_name = raw_first or (f"@{raw_username}" if raw_username else "Player")

        ensure_user(
            tg_id=message.from_user.id,
            username=raw_username,
            first_name=raw_first or "Player",
            referrer_id=ref_id,
        )
        s = get_settings()
        sym = html.escape(str(s["token_symbol"]))
        safe_name = html.escape(display_name)

        message_text = (
            f"Hi! 👋 I’m <b>{safe_name}</b>.\n\n"
            f"I’ll track your {sym} cycles while you complete tasks and invite friends. "
            f"Tap Start Mining below to open the app and collect rewards!"
        )

        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("Start Mining", web_app=WebAppInfo(url=get_webapp_url())))
        bot.send_message(message.chat.id, message_text, reply_markup=kb)
    except Exception as exc:
        print("HANDLE_START_ERR:", repr(exc), flush=True)


@bot.message_handler(commands=["admin"])
def handle_admin(message):
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "Admin access only.")
        return
    s = get_settings()
    pending_count = withdrawals_col.count_documents({"status": "pending"})
    text = (
        f"<b>{html.escape(str(s['bot_title']))} Admin Control</b>\n"
        f"Joining Bonus: <b>{s['joining_bonus']} {html.escape(str(s['token_symbol']))}</b>\n"
        f"Reward / Cycle: <b>{s['reward_per_cycle']} {html.escape(str(s['token_symbol']))}</b>\n"
        f"Cycle Duration: <b>{s['cycle_hours']} hrs</b>\n"
        f"Ad Reward: <b>{s['ad_reward']} {html.escape(str(s['token_symbol']))}</b>\n"
        f"Ad Batch: <b>{s['ad_batch_limit']} ads</b> / <b>{s['ad_cooldown_sec']}s</b> / <b>{s['ad_batch_cooldown_hours']}h cooldown</b>\n"
        f"Min Withdraw: <b>{s['min_withdraw']} {html.escape(str(s['token_symbol']))}</b>\n"
        f"Min Verified Referrals: <b>{s['min_referrals']}</b>\n"
        f"Ref Bonus: <b>{s['ref_bonus']} {html.escape(str(s['token_symbol']))}</b>\n"
        f"Required Channel: <b>{html.escape(str(s.get('required_channel') or 'None'))}</b>\n"
        f"Withdraw Unlock Date: <b>{html.escape(str(s['withdraw_unlock_date']))}</b>\n"
        f"Pending Withdrawals: <b>{pending_count}</b>"
    )
    bot.reply_to(message, text)


def _apply_wd_decision(wd_id: str, action: str):
    wd = withdrawals_col.find_one({"wd_id": wd_id})
    if not wd:
        return False, "Request not found"
    if wd.get("status") != "pending":
        return False, f"Already {wd['status']}"

    s = get_settings()
    sym = html.escape(str(s["token_symbol"]))

    if action == "approve":
        withdrawals_col.update_one(
            {"wd_id": wd_id, "status": "pending"},
            {"$set": {"status": "approved", "reviewed_at": int(time.time())}},
        )
        try:
            bot.send_message(
                wd["tg_id"],
                f"Your withdrawal of <b>{float(wd['amount']):.4f} {sym}</b> to <code>{html.escape(str(wd['wallet_address']))}</code> has been <b>APPROVED</b>.",
            )
        except Exception:
            pass
        return True, "Approved"
    else:
        wd_updated = withdrawals_col.find_one_and_update(
            {"wd_id": wd_id, "status": "pending"},
            {"$set": {"status": "rejected", "reviewed_at": int(time.time())}},
        )
        if not wd_updated:
            return False, "Already processed"
        users_col.update_one({"tg_id": wd["tg_id"]}, {"$inc": {"balance": float(wd["amount"])}})
        try:
            bot.send_message(
                wd["tg_id"],
                f"Your withdrawal of <b>{float(wd['amount']):.4f} {sym}</b> was <b>REJECTED</b> and refunded to your balance.",
            )
        except Exception:
            pass
        return True, "Rejected & refunded"


@bot.callback_query_handler(func=lambda call: call.data.startswith(("wd_approve:", "wd_reject:")))
def handle_wd_callback(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
        return
    raw_action, wd_id = call.data.split(":", 1)
    action = "approve" if raw_action == "wd_approve" else "reject"
    ok, msg = _apply_wd_decision(wd_id, action)
    if not ok:
        bot.answer_callback_query(call.id, msg, show_alert=True)
        return
    label = "<b>APPROVED</b> by admin." if action == "approve" else "<b>REJECTED &amp; REFUNDED</b>."
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=call.message.html_text + "\n\n" + label,
        )
    except Exception:
        pass
    bot.answer_callback_query(call.id, msg)


@app.route("/")
@app.route("/health")
def index():
    if request.path == "/health":
        return jsonify({"status": "ok"}), 200
    s = get_settings()
    return render_template(
        "index.html",
        token_symbol=s["token_symbol"],
        bot_title=s["bot_title"],
        adsgram_block_id=ADSGRAM_BLOCK_ID,
        monetag_zone_id=MONETAG_ZONE_ID,
    )


@app.route("/api/state", methods=["POST"])
def api_state():
    data = request.get_json(silent=True) or {}
    tg_id = data.get("tg_id")
    if not tg_id:
        return jsonify({"error": "tg_id is required"}), 400
    tg_id = int(tg_id)
    ref_id = int(data["start_param"]) if str(data.get("start_param") or "").isdigit() else None
    user = ensure_user(tg_id, data.get("username", ""), data.get("first_name", ""), referrer_id=ref_id)
    sync_referrer_qualification(tg_id)
    user = users_col.find_one({"tg_id": tg_id}) or user
    s = get_settings()

    req_channel = normalize_channel_handle(s.get("required_channel") or "")
    channel_verified, ch_err = is_user_channel_verified(tg_id, s)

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
        "ads": build_ad_state(user, s),
        "adsgram_block_id": ADSGRAM_BLOCK_ID,
        "monetag_zone_id": MONETAG_ZONE_ID,
        "withdrawals": wds,
        "withdraw_unlocked": withdraw_unlocked,
        "channel_verified": channel_verified,
        "channel_check_error": ch_err,
        "rules": {
            "joining_bonus": float(s.get("joining_bonus", 10.0)),
            "min_withdraw": float(s["min_withdraw"]),
            "min_referrals": min_refs,
            "ref_bonus": float(s["ref_bonus"]),
            "required_channel": req_channel,
            "required_tasks_count": req_count,
            "withdraw_unlock_date": (s.get("withdraw_unlock_date") or "").strip(),
        },
    })


@app.route("/api/mine/start", methods=["POST"])
def api_mine_start():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify({"error": "tg_id is required"}), 400
    user = ensure_user(tg_id)
    s = get_settings()
    req_channel = normalize_channel_handle(s.get("required_channel") or "")
    ok, _ = is_user_channel_verified(tg_id, s)
    if req_channel and not ok:
        return jsonify({
            "error": f"Join {req_channel} first, then verify to start mining.",
            "code": "CHANNEL_REQUIRED",
            "required_channel": req_channel,
        }), 403

    now = int(time.time())
    if user.get("mining_ends_at") and now < int(user["mining_ends_at"]):
        return jsonify({"error": "Mining cycle is already active."}), 400
    ends_at = now + int(float(s["cycle_hours"]) * 3600)
    users_col.update_one(
        {"tg_id": tg_id},
        {"$set": {"mining_started_at": now, "mining_ends_at": ends_at, "mining_notified_at": None}},
    )
    return jsonify({"ok": True, "ends_at": ends_at})


@app.route("/api/mine/claim", methods=["POST"])
def api_mine_claim():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify({"error": "tg_id is required"}), 400
    ensure_user(tg_id)
    s = get_settings()
    now = int(time.time())
    reward = float(s["reward_per_cycle"])
    updated = users_col.find_one_and_update(
        {"tg_id": tg_id, "mining_ends_at": {"$lte": now, "$ne": None}},
        {
            "$inc": {"balance": reward, "earnings.mining": reward},
            "$set": {"mining_started_at": None, "mining_ends_at": None, "mining_notified_at": None},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return jsonify({"error": "Nothing to claim yet."}), 400
    return jsonify({"ok": True, "reward": reward, "balance": float(updated["balance"])})


@app.route("/api/ads/claim", methods=["POST"])
def api_ads_claim():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    if not tg_id:
        return jsonify({"error": "tg_id is required"}), 400
    if not data.get("ad_completed"):
        return jsonify({"error": "Please complete the ad to receive the reward."}), 400

    user = ensure_user(tg_id)
    s = get_settings()
    req_channel = normalize_channel_handle(s.get("required_channel") or "")
    ok, _ = is_user_channel_verified(tg_id, s)
    if req_channel and not ok:
        return jsonify({
            "error": f"Join {req_channel} first to verify rewards.",
            "code": "CHANNEL_REQUIRED",
            "required_channel": req_channel,
        }), 403

    now = int(time.time())
    batch_limit = max(1, int(s.get("ad_batch_limit", 6)))
    ad_cooldown = max(5, int(s.get("ad_cooldown_sec", 30)))
    batch_cooldown_sec = int(float(s.get("ad_batch_cooldown_hours", 2.5)) * 3600)
    reward = float(s.get("ad_reward", 0.5))

    batch_until = int(user.get("ad_batch_cooldown_until") or 0)
    if batch_until > now:
        rem = batch_until - now
        hrs = rem / 3600.0
        return jsonify({
            "error": f"Batch limit reached. Please wait {hrs:.1f} hours before watching ads again.",
            "remaining_sec": rem,
        }), 429

    watches = int(user.get("ad_watches_in_batch") or 0) if batch_until <= now else 0
    last_watch = int(user.get("ad_last_watch_at") or 0)
    if watches > 0 and now < last_watch + ad_cooldown:
        rem = (last_watch + ad_cooldown) - now
        return jsonify({
            "error": f"Please wait {rem} seconds before watching the next ad.",
            "remaining_sec": rem,
        }), 429

    new_watches = watches + 1
    new_batch_until = (now + batch_cooldown_sec) if new_watches >= batch_limit else 0

    updated = users_col.find_one_and_update(
        {"tg_id": tg_id},
        {
            "$inc": {"balance": reward, "earnings.tasks": reward},
            "$set": {
                "ad_watches_in_batch": 0 if new_watches >= batch_limit else new_watches,
                "ad_last_watch_at": now,
                "ad_batch_cooldown_until": new_batch_until,
                "last_active_at": now,
                "inactive_reminded_at": None,
            },
        },
        return_document=ReturnDocument.AFTER,
    )
    return jsonify({
        "ok": True,
        "reward": reward,
        "balance": float(updated["balance"]),
        "watches_in_batch": 0 if new_watches >= batch_limit else new_watches,
        "batch_limit": batch_limit,
        "batch_completed": new_watches >= batch_limit,
        "batch_cooldown_hours": float(s.get("ad_batch_cooldown_hours", 2.5)),
    })


@app.route("/api/task/claim", methods=["POST"])
def api_task_claim():
    data = request.get_json(silent=True) or {}
    tg_id = int(data.get("tg_id") or 0)
    task_id = (data.get("task_id") or "").strip()
    if not tg_id or not task_id:
        return jsonify({"error": "Missing parameters."}), 400

    s = get_settings()
    task = next((t for t in s.get("tasks", []) if t["task_id"] == task_id), None)
    if not task:
        return jsonify({"error": "Task not found."}), 404

    req_channel = normalize_channel_handle(s.get("required_channel") or "")
    ok, _ = is_user_channel_verified(tg_id, s)
    if req_channel and not ok:
        return jsonify({
            "error": f"Join {req_channel} first to verify tasks.",
            "code": "CHANNEL_REQUIRED",
            "required_channel": req_channel,
        }), 403

    task_chat = extract_tg_chat_ref(task)
    if task_chat and not is_user_in_chat(tg_id, task_chat):
        return jsonify({
            "error": f"Please join {task_chat} first before claiming this task.",
            "code": "TASK_CHANNEL_REQUIRED",
            "required_channel": task_chat,
        }), 403

    ensure_user(tg_id)
    reward = float(task["reward"])
    updated = users_col.find_one_and_update(
        {"tg_id": tg_id, "completed_tasks": {"$ne": task_id}},
        {"$addToSet": {"completed_tasks": task_id}, "$inc": {"balance": reward, "earnings.tasks": reward}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        return jsonify({"error": "Task already claimed."}), 400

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
        return jsonify({"error": "Invalid amount."}), 400

    if not math.isfinite(amount) or amount <= 0:
        return jsonify({"error": "Invalid amount."}), 400
    if not tg_id or len(wallet) < 10:
        return jsonify({"error": "Enter a valid Trust Wallet address."}), 400

    user = ensure_user(tg_id)
    s = get_settings()

    if not is_withdraw_date_open(s):
        return jsonify({"error": f"Withdrawals open on {s.get('withdraw_unlock_date')}."}), 400
    if amount < float(s["min_withdraw"]):
        return jsonify({"error": f"Minimum withdrawal is {s['min_withdraw']} {s['token_symbol']}."}), 400
    if int(user.get("referrals_count", 0)) < int(s["min_referrals"]):
        return jsonify({"error": f"At least {s['min_referrals']} verified referrals required."}), 400

    debited = users_col.find_one_and_update(
        {"tg_id": tg_id, "balance": {"$gte": amount}},
        {"$inc": {"balance": -amount}, "$set": {"wallet_address": wallet}},
        return_document=ReturnDocument.AFTER,
    )
    if not debited:
        return jsonify({"error": "Insufficient balance."}), 400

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


# ---------------- BLOGGER ADMIN API ----------------

@app.route("/api/admin/state", methods=["POST"])
def api_admin_state():
    if not is_admin_request_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    s = get_settings()
    s_clean = {k: v for k, v in s.items() if k != "_id"}
    users_count = users_col.count_documents({})
    pending_wds = list(withdrawals_col.find({"status": "pending"}, {"_id": 0}).sort("created_at", -1).limit(50))
    return jsonify({
        "ok": True,
        "settings": s_clean,
        "stats": {"users_count": users_count, "pending_withdrawals_count": len(pending_wds)},
        "pending_withdrawals": pending_wds,
    })


@app.route("/api/admin/settings", methods=["POST"])
def api_admin_settings():
    if not is_admin_request_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    allowed_floats = (
        "joining_bonus", "reward_per_cycle", "cycle_hours", "min_withdraw",
        "ref_bonus", "ad_reward", "ad_batch_cooldown_hours", "inactive_reminder_hours",
    )
    allowed_ints = ("min_referrals", "ad_batch_limit", "ad_cooldown_sec")
    allowed_strs = ("bot_title", "token_symbol", "withdraw_unlock_date", "required_channel")

    patch = {}
    for k in allowed_floats:
        if k in data:
            try:
                val = float(data[k])
                if math.isfinite(val) and val >= 0:
                    patch[k] = val
            except (TypeError, ValueError):
                pass
    for k in allowed_ints:
        if k in data:
            try:
                val = int(data[k])
                if val >= 0:
                    patch[k] = val
            except (TypeError, ValueError):
                pass
    for k in allowed_strs:
        if k in data:
            patch[k] = str(data[k]).strip()

    s = update_settings(patch)
    s_clean = {k: v for k, v in s.items() if k != "_id"}
    return jsonify({"ok": True, "settings": s_clean})


@app.route("/api/admin/broadcast", methods=["POST"])
def api_admin_broadcast():
    if not is_admin_request_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Broadcast text is required"}), 400

    sent = 0
    failed = 0
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Open App", web_app=WebAppInfo(url=get_webapp_url())))

    cursor = users_col.find({}, {"_id": 0, "tg_id": 1})
    for u in cursor:
        tg_id = u.get("tg_id")
        if not tg_id:
            continue
        try:
            bot.send_message(int(tg_id), text, reply_markup=kb)
            sent += 1
        except Exception:
            failed += 1
        if (sent + failed) % 25 == 0:
            time.sleep(0.2)

    return jsonify({"ok": True, "sent": sent, "failed": failed})


@app.route("/api/admin/tasks", methods=["POST"])
def api_admin_tasks():
    if not is_admin_request_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "add").strip().lower()
    s = get_settings()
    tasks = list(s.get("tasks") or [])

    if action == "delete":
        task_id = (data.get("task_id") or "").strip()
        tasks = [t for t in tasks if str(t.get("task_id")) != task_id]
        update_settings({"tasks": tasks})
        return jsonify({"ok": True, "tasks": tasks})

    task_id = (data.get("task_id") or f"task_{int(time.time())}").strip()
    title = (data.get("title") or "").strip()
    url = (data.get("url") or "").strip()
    channel = normalize_channel_handle(data.get("channel") or "")
    try:
        reward = float(data.get("reward") or 0)
    except (TypeError, ValueError):
        reward = 0.0
    if not title or reward <= 0:
        return jsonify({"error": "Task title and positive reward required"}), 400

    tasks = [t for t in tasks if str(t.get("task_id")) != task_id]
    task_doc = {"task_id": task_id, "title": title, "reward": reward, "url": url}
    if channel:
        task_doc["channel"] = channel
    tasks.append(task_doc)
    update_settings({"tasks": tasks})
    return jsonify({"ok": True, "tasks": tasks})


@app.route("/api/admin/withdrawals/<wd_id>/<action>", methods=["POST"])
def api_admin_withdrawal_action(wd_id, action):
    if not is_admin_request_authorized():
        return jsonify({"error": "Unauthorized"}), 401
    if action not in ("approve", "reject"):
        return jsonify({"error": "Invalid action"}), 400
    ok, msg = _apply_wd_decision(wd_id, action)
    if not ok:
        return jsonify({"error": msg}), 400
    return jsonify({"ok": True, "message": msg})


@app.route(f"/webhook/{BOT_TOKEN}", methods=["POST"])
def telegram_webhook():
    if WEBHOOK_SECRET:
        token_hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(token_hdr, WEBHOOK_SECRET):
            return "Forbidden", 403
    try:
        raw = request.get_data().decode("utf-8", errors="replace")
        update = telebot.types.Update.de_json(raw)
        if not update:
            return "OK", 200
        if update.message and (update.message.text or "").strip().startswith("/start"):
            handle_start(update.message)
        else:
            bot.process_new_updates([update])
    except Exception as exc:
        print("WEBHOOK_ERR:", repr(exc), flush=True)
    return "OK", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
