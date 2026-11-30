import asyncio
import json
import os
import re
import threading
import time
from flask import Flask
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import AuthKeyUnregisteredError, UserDeactivatedBanError
from telethon.tl.functions.messages import SendReactionRequest, GetMessagesReactionsRequest
from telethon.tl.types import ReactionEmoji

# ================= ENV CONFIG =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
API_ID = int(os.environ.get("API_ID", "0").strip())
API_HASH = os.environ.get("API_HASH", "").strip()
CHANNEL_ID = int(os.environ.get("CHANNEL_ID", "0").strip())
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0").strip())
SCANNER_SESSION = os.environ.get("SCANNER_SESSION", "").strip()
PORT = int(os.environ.get("PORT", "10000").strip())

STATE_FILE = "runtime_state.json"

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)

loop = asyncio.new_event_loop()


def run_loop(target_loop):
    asyncio.set_event_loop(target_loop)
    target_loop.run_forever()


threading.Thread(target=run_loop, args=(loop,), daemon=True).start()


# ================= FLASK HEALTH CHECK =================
@app.route("/")
def health_check():
    return "Bot is running!", 200


def run_flask():
    app.run(host="0.0.0.0", port=PORT)


# ================= NORMAL FILE STATE =================
def load_state():
    if not os.path.exists(STATE_FILE):
        return {
            "is_checking": False,
            "last_found": None,
        }
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "is_checking": False,
            "last_found": None,
        }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


# ================= PARSING HELPERS =================
def parse_session_from_text(text):
    if not text or "🔑 Session:" not in text:
        return None, None

    phone_match = re.search(r"📱\s*(\+?\d[\d\s-]{6,})", text)
    after_key = text.split("🔑 Session:", 1)[1].strip()
    if not after_key:
        return None, None

    first_line = after_key.splitlines()[0].strip()
    session_str = first_line.rstrip(")").strip()
    phone = phone_match.group(1).strip() if phone_match else "Unknown"

    if len(session_str) < 20:
        return None, None
    return phone, session_str


def extract_otp_code(raw_text):
    if not raw_text:
        return None
    match = re.search(r"\b(\d{5})\b", raw_text)
    if match:
        return match.group(1)
    fallback = re.search(r"\b(\d{4,6})\b", raw_text)
    return fallback.group(1) if fallback else None


# ================= KEYBOARDS =================
def main_menu_keyboard():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🔍 Check Sessions", callback_data="check_sessions"))
    return kb


def active_session_keyboard():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📩 Get OTP", callback_data="get_otp"))
    kb.add(InlineKeyboardButton("🔍 Check Next Session", callback_data="check_sessions"))
    return kb


# ================= TELETHON LOGIC =================
async def has_heart_or_thumbs_up(scanner_client, peer, msg_id):
    """মেসেজে ইতিমধ্যে ❤️ বা 👍 রিঅ্যাকশন আছে কি না চেক করে।"""
    try:
        res = await scanner_client(GetMessagesReactionsRequest(peer=peer, id=[msg_id]))
        for update in getattr(res, "updates", []):
            reactions = getattr(update, "reactions", None)
            if reactions and getattr(reactions, "results", None):
                for r in reactions.results:
                    emoticon = getattr(getattr(r, "reaction", None), "emoticon", None)
                    if emoticon in ("❤️", "❤", "👍"):
                        return True

        msgs = await scanner_client.get_messages(peer, ids=msg_id)
        msg_obj = msgs[0] if isinstance(msgs, list) else msgs
        if msg_obj and getattr(msg_obj, "reactions", None):
            for r in getattr(msg_obj.reactions, "results", []) or []:
                emoticon = getattr(getattr(r, "reaction", None), "emoticon", None)
                if emoticon in ("❤️", "❤", "👍"):
                    return True
    except Exception as e:
        print(f"Reaction check error on msg {msg_id}: {e}")
    return False


async def set_emoji_reaction(scanner_client, peer, msg_id, emoji_str):
    """মেসেজে ❤️ বা 👍 রিঅ্যাকশন দেয়।"""
    try:
        await scanner_client(
            SendReactionRequest(
                peer=peer,
                msg_id=msg_id,
                reaction=[ReactionEmoji(emoticon=emoji_str)],
            )
        )
    except Exception as e:
        print(f"Failed to set reaction {emoji_str} on {msg_id}: {e}")


async def check_target_session(session_str):
    """সেশন স্ট্রিং অ্যাক্টিভ কি না যাচাই করে।"""
    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return False, None
        me = await client.get_me()
        phone = f"+{me.phone}" if me and getattr(me, "phone", None) else None
        return True, phone
    except (AuthKeyUnregisteredError, UserDeactivatedBanError):
        return False, None
    except Exception as e:
        print(f"Session check error: {e}")
        return False, None
    finally:
        if client.is_connected():
            await client.disconnect()


async def scan_channel_top_to_bottom(chat_id):
    """চ্যানেলের মেসেজ ওপর থেকে নিচে চেক করে; ❤️ বা 👍 থাকলে বাদ দেয়; প্রথম অ্যাক্টিভ পেলে থামে।"""
    state = load_state()
    if state.get("is_checking"):
        bot.send_message(ADMIN_ID, "⚠️ ইতিমধ্যে একটি সেশন চেকিং চলছে। একটু অপেক্ষা করুন।")
        return

    state["is_checking"] = True
    save_state(state)

    scanner = TelegramClient(StringSession(SCANNER_SESSION), API_ID, API_HASH)
    found_active = False

    try:
        await scanner.connect()
        if not await scanner.is_user_authorized():
            bot.send_message(
                ADMIN_ID,
                "❌ SCANNER_SESSION ভ্যালিড নয়। সঠিক StringSession দিন।",
            )
            return

        entity = await scanner.get_entity(chat_id)
        msgs = []
        async for msg in scanner.iter_messages(entity, reverse=True):
            if msg and (msg.text or msg.message):
                msgs.append(msg)

        for msg in msgs:
            if await has_heart_or_thumbs_up(scanner, entity, msg.id):
                continue

            raw_text = msg.text or msg.message or ""
            parsed_phone, target_session = parse_session_from_text(raw_text)
            if not target_session:
                continue

            is_alive, real_phone = await check_target_session(target_session)
            final_phone = real_phone or parsed_phone or "Unknown"

            if is_alive:
                await set_emoji_reaction(scanner, entity, msg.id, "👍")
                found_active = True

                state = load_state()
                state["last_found"] = {
                    "phone": final_phone,
                    "session": target_session,
                    "msg_id": msg.id,
                }
                save_state(state)

                bot.send_message(
                    ADMIN_ID,
                    f"✅ *Active Session Found!*\n\n"
                    f"📱 *Number:* `{final_phone}`\n"
                    f"🔑 *Session String:*\n`{target_session}`\n\n"
                    f"নম্বরটিতে OTP পাঠিয়ে নিচের *Get OTP* বাটনে চাপ দিন।",
                    parse_mode="Markdown",
                    reply_markup=active_session_keyboard(),
                )
                break
            else:
                await set_emoji_reaction(scanner, entity, msg.id, "❤️")

            await asyncio.sleep(1)

        if not found_active:
            bot.send_message(
                ADMIN_ID,
                "ℹ️ নতুন কোনো অ্যাক্টিভ সেশন পাওয়া যায়নি।",
                reply_markup=main_menu_keyboard(),
            )

    except Exception as e:
        bot.send_message(
            ADMIN_ID,
            f"❌ চেকিংয়ে সমস্যা হয়েছে:\n`{e}`",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard(),
        )
    finally:
        if scanner.is_connected():
            await scanner.disconnect()
        state = load_state()
        state["is_checking"] = False
        save_state(state)


async def fetch_latest_777000_otp(session_str):
    """সেশন থেকে 777000-এর OTP কোড পড়ে নিয়ে আসে।"""
    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return None, "এই সেশনটি এখন আর অ্যাক্টিভ নেই।"

        deadline = time.time() + 25
        while time.time() < deadline:
            messages = await client.get_messages(777000, limit=5)
            for m in messages or []:
                raw = m.message or m.raw_text or ""
                code = extract_otp_code(raw)
                if code:
                    return code, raw
            await asyncio.sleep(2)

        return None, "777000 থেকে কোনো OTP পাওয়া যায়নি। আগে নম্বরটিতে OTP পাঠিয়ে আবার Get OTP চাপুন।"
    except Exception as e:
        return None, f"OTP আনতে সমস্যা হয়েছে: {e}"
    finally:
        if client.is_connected():
            await client.disconnect()


# ================= BOT HANDLERS =================
@bot.message_handler(commands=["start"])
def handle_start(message):
    if message.from_user.id != ADMIN_ID:
        return
    bot.reply_to(
        message,
        "👋 নিচের *Check Sessions* বাটনে চাপ দিয়ে চ্যানেলের সেশন চেক শুরু করুন।",
        parse_mode="Markdown",
        reply_markup=main_menu_keyboard(),
    )


@bot.callback_query_handler(func=lambda call: call.data == "check_sessions")
def callback_check_sessions(call):
    if call.from_user.id != ADMIN_ID:
        return
    bot.answer_callback_query(call.id, "চেকিং শুরু হচ্ছে...")
    bot.send_message(
        ADMIN_ID,
        "🔎 চ্যানেলের মেসেজগুলো ওপর থেকে নিচে চেক করা হচ্ছে...",
    )
    asyncio.run_coroutine_threadsafe(scan_channel_top_to_bottom(CHANNEL_ID), loop)


@bot.callback_query_handler(func=lambda call: call.data == "get_otp")
def callback_get_otp(call):
    if call.from_user.id != ADMIN_ID:
        return

    state = load_state()
    last_found = state.get("last_found")
    if not last_found or not last_found.get("session"):
        bot.answer_callback_query(call.id, "কোনো অ্যাক্টিভ সেশন পাওয়া যায়নি।", show_alert=True)
        return

    bot.answer_callback_query(call.id, "OTP খোঁজা হচ্ছে...")
    wait_msg = bot.send_message(
        ADMIN_ID,
        f"⏳ `{last_found['phone']}` নম্বরের জন্য `777000` থেকে OTP আনা হচ্ছে...",
        parse_mode="Markdown",
    )

    async def _run_otp():
        code, raw = await fetch_latest_777000_otp(last_found["session"])
        if code:
            bot.edit_message_text(
                chat_id=ADMIN_ID,
                message_id=wait_msg.message_id,
                text=(
                    f"🔐 *OTP Received!*\n\n"
                    f"📱 *Number:* `{last_found['phone']}`\n"
                    f"🔢 *OTP:* `{code}`\n\n"
                    f"📩 *Message:*\n{raw}"
                ),
                parse_mode="Markdown",
                reply_markup=active_session_keyboard(),
            )
        else:
            bot.edit_message_text(
                chat_id=ADMIN_ID,
                message_id=wait_msg.message_id,
                text=f"⚠️ {raw}",
                reply_markup=active_session_keyboard(),
            )

    asyncio.run_coroutine_threadsafe(_run_otp(), loop)


def start_polling_forever():
    while True:
        try:
            bot.infinity_polling(skip_pending=True)
        except Exception as e:
            print(f"Polling error: {e}")
            time.sleep(3)


if __name__ == "__main__":
    if not all([BOT_TOKEN, API_ID, API_HASH, CHANNEL_ID, ADMIN_ID, SCANNER_SESSION]):
        print("ERROR: Missing environment variables.")
    threading.Thread(target=run_flask, daemon=True).start()
    print("Bot is running...")
    start_polling_forever()
