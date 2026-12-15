import os
import json
import logging
import threading
import random
import re
import time
import html
import requests
from flask import Flask
import telebot
from telebot import types
from telebot.types import MessageEntity
from telebot.apihelper import ApiTelegramException

# ═════════════════════════════════════════════
# CONFIG
# ═════════════════════════════════════════════
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9074668827:AAGvKtyh_kT9TkVeNYmkISRjQ1-jIlblvRI")
ADMIN_IDS = [8498419947, 7110890463]
API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

DATA_FILE = os.path.join(os.getcwd(), "data.json")

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)

DEFAULT_DATA = {
    "users": [],
    "req_users": [],
    "welcome_contents": [], # List of dicts: {"type": "text/photo/video/doc", "content": "...", "caption": "...", "buttons": []}
    "premium_emoji_map": {},
    "auto_accept": False,          # join request auto-accept ON/OFF
    "pending_requests": [],        # [{"user_id", "chat_id", "name", "welcomed"}] jo accept nahi hui
    "req_chats": {},               # {chat_id(str): title} jin channels se request aayi
    "bottom_buttons": [],          # users ki chat me neeche wali keyboard
    "bottom_labels_seen": [],      # purane labels (stale keyboard handle karne ke liye)
}

def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                # migrate old join_message to welcome_contents if exists
                if "join_message" in d and not d.get("welcome_contents"):
                    jm = d.pop("join_message")
                    if isinstance(jm, dict) and jm.get("content"):
                        d["welcome_contents"] = [jm]
                    elif isinstance(jm, str) and jm:
                        d["welcome_contents"] = [{"type": "text", "content": jm, "caption": "", "buttons": []}]
                
                for k, v in DEFAULT_DATA.items():
                    if k not in d:
                        d[k] = v.copy() if isinstance(v, (dict, list)) else v
                return d
        except Exception as e:
            logger.error(f"load_data: {e}")
    return {k: (v.copy() if isinstance(v, (dict, list)) else v) for k, v in DEFAULT_DATA.items()}

def save_data():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"save_data: {e}")

data = load_data()
states: dict[int, dict] = {}
notified_users = set()

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

def add_user(uid: int):
    if uid not in data["users"]:
        data["users"].append(uid)
        save_data()

def add_req_user(uid: int):
    if uid not in data["req_users"]:
        data["req_users"].append(uid)
    add_user(uid)
    save_data()

# ═════════════════════════════════════════════
# EMOJI CONVERTER
# ═════════════════════════════════════════════
def convert_premium_emojis(text: str):
    if not text:
        return text, []
    emoji_map = data.get("premium_emoji_map", {})
    if not emoji_map:
        return text, []
    
    entities = []
    for plan_emoji, emoji_ids in emoji_map.items():
        start = 0
        while True:
            pos = text.find(plan_emoji, start)
            if pos == -1:
                break
            utf16_offset = len(text[:pos].encode('utf-16-le')) // 2
            utf16_length = len(plan_emoji.encode('utf-16-le')) // 2
            selected_id = emoji_ids[0]  # Stable choice: same plain-text emoji always maps to the first learned ID
            entities.append(MessageEntity(
                type="custom_emoji",
                offset=utf16_offset,
                length=utf16_length,
                custom_emoji_id=selected_id
            ))
            start = pos + len(plan_emoji)
    entities.sort(key=lambda x: x.offset)
    return text, entities

# ═════════════════════════════════════════════
# BUTTONS PARSER
# ═════════════════════════════════════════════
def parse_content_ids(value: str) -> list | None:
    """Content numbers parse karo: '1' -> [1], '1-3' -> [1,2,3], '1,4' -> [1,4], '1-2,5' -> [1,2,5].
    Valid na ho to None."""
    value = (value or "").strip().replace(" ", "")
    if not re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", value):
        return None
    ids: list = []
    for part in value.split(","):
        if "-" in part:
            a, b = (int(x) for x in part.split("-"))
            if a > b:
                a, b = b, a
            if b - a > 49:
                return None
            nums = range(a, b + 1)
        else:
            nums = [int(part)]
        for n in nums:
            if n < 1:
                return None
            if n not in ids:
                ids.append(n)
    return ids or None


def button_content_ids(b: dict) -> list | None:
    """Button content-button hai to uske content numbers (purane 'content_no' format ke saath compatible)."""
    ids = b.get("content_ids")
    if ids:
        return ids
    if b.get("content_no"):
        return [int(b["content_no"])]
    return None


def parse_buttons(text: str) -> list:
    """Parse button lines: Text | URL ya content number(s) /color/row:N (order kuch bhi)."""
    btns = []
    if not text:
        return btns

    color_map = {
        "blue": "primary", "primary": "primary",
        "green": "success", "success": "success",
        "red": "danger", "danger": "danger",
    }

    for line in text.strip().splitlines():
        if "|" not in line:
            continue

        label, value = line.split("|", 1)
        label = label.strip()
        value = value.strip()
        if not label or not value:
            continue

        color = None
        row = None  # None = user ne row nahi diya -> button apni alag line me aayega

        # Row aur color kisi bhi order me ho sakte hain:
        #   url/blue/row:1   ya   url/row:1/blue
        # Pehle code sirf "row" ko end se hatata tha, isliye "/row:1/blue" likhne par
        # row ignore ho jata tha aur URL me "/row:1" chipak jata tha.
        while True:
            row_match = re.search(r"/row:(\d+)\s*$", value, flags=re.IGNORECASE)
            if row_match and row is None:
                row = max(0, int(row_match.group(1)))
                value = value[:row_match.start()].rstrip()
                continue

            color_match = re.search(
                r"/(?:color:)?(blue|green|red|primary|success|danger)\s*$",
                value,
                flags=re.IGNORECASE,
            )
            if color_match and color is None:
                color = color_map[color_match.group(1).lower()]
                value = value[:color_match.start()].rstrip()
                continue

            break

        url = value.strip()
        content_ids = parse_content_ids(url)
        if content_ids:
            # URL ki jagah number(s) (jaise 1 ya 1-2) = "ye content(s) bhejo" wala button
            if len("sendc_" + ",".join(str(i) for i in content_ids)) > 64:
                continue  # Telegram callback_data limit (64 bytes)
        elif not url.startswith(("http://", "https://", "tg://")):
            continue

        # Premium custom emoji can be used as the button icon when placed
        # at the beginning of the label. Telegram displays it before the text.
        icon_custom_emoji_id = None
        emoji_map = data.get("premium_emoji_map", {})
        for premium_emoji, emoji_ids in emoji_map.items():
            if premium_emoji and label.startswith(premium_emoji) and emoji_ids:
                icon_custom_emoji_id = str(emoji_ids[0])  # Keep button icon mapping stable for duplicate plain-text emojis
                label = label[len(premium_emoji):].lstrip()
                break

        btns.append({
            "text": label,
            "url": None if content_ids else url,
            "content_ids": content_ids,
            "color": color,
            "row": row,
            "icon_custom_emoji_id": icon_custom_emoji_id
        })
        if len(btns) >= 10:
            break

    # Jin buttons me row nahi di gayi, unhe alag-alag line (row) me daalo.
    # Same row number likhoge to wo buttons side-by-side aayenge.
    next_row = max([b["row"] for b in btns if b["row"] is not None], default=-1) + 1
    for b in btns:
        if b["row"] is None:
            b["row"] = next_row
            next_row += 1

    return btns

def build_raw_keyboard(btns: list) -> dict | None:
    if not btns:
        return None
    rows = {}
    for b in btns:
        r = b.get("row", 0)
        rows.setdefault(r, [])
        ids = button_content_ids(b)
        if ids:
            # Content button: dabane par wo content(s) user ko bot me bheje jayenge
            item = {"text": b["text"], "callback_data": "sendc_" + ",".join(str(i) for i in ids)}
        else:
            item = {"text": b["text"], "url": b["url"]}
        if b.get("color"):
            item["style"] = b["color"]
        if b.get("icon_custom_emoji_id"):
            item["icon_custom_emoji_id"] = str(b["icon_custom_emoji_id"])
        rows[r].append(item)
    keyboard = [rows[k] for k in sorted(rows.keys())]
    return {"inline_keyboard": keyboard}


def build_reply_keyboard(btns: list, styled: bool = True) -> dict | None:
    """Users ki chat me NEECHE wali keyboard (4-square icon wali). Sirf text jaata hai,
    dabane par bot ko wahi text message aata hai (on_bottom_button usse handle karta hai)."""
    if not btns:
        return None
    rows = {}
    for b in btns:
        item = {"text": b["text"]}
        if styled:
            if b.get("color"):
                item["style"] = b["color"]
            if b.get("icon_custom_emoji_id"):
                item["icon_custom_emoji_id"] = str(b["icon_custom_emoji_id"])
        rows.setdefault(b.get("row", 0), []).append(item)
    return {"keyboard": [rows[k] for k in sorted(rows.keys())], "resize_keyboard": True}

# ═════════════════════════════════════════════
# TELEGRAM INLINE KEYBOARD HELPER
# ═════════════════════════════════════════════
def apply_raw_keyboard(chat_id: int, message_id: int, raw_kb: dict) -> bool:
    """Attach a styled inline keyboard and report Telegram API errors."""
    try:
        response = requests.post(
            f"{API_URL}/editMessageReplyMarkup",
            json={"chat_id": chat_id, "message_id": message_id, "reply_markup": raw_kb},
            timeout=20,
        )
        result = response.json()
        if response.ok and result.get("ok"):
            return True
        logger.warning(
            "editMessageReplyMarkup failed (%s): %s",
            response.status_code,
            result.get("description", response.text[:500]),
        )
    except Exception as e:
        logger.warning("apply_raw_keyboard %s: %s", chat_id, e)
    return False

# ═════════════════════════════════════════════
# SEND HELPERS
# ═════════════════════════════════════════════
def entities_to_api(entities):
    """Convert Telegram entities to Bot API JSON, retaining each original custom emoji ID."""
    converted = []
    for ent in entities or []:
        item = {"type": ent.type, "offset": ent.offset, "length": ent.length}
        for field in ("url", "language", "custom_emoji_id"):
            value = getattr(ent, field, None)
            if value is not None:
                item[field] = str(value) if field == "custom_emoji_id" else value
        user = getattr(ent, "user", None)
        if user is not None:
            try:
                item["user"] = user.to_dict()
            except Exception:
                pass
        converted.append(item)
    return converted


def send_premium(chat_id: int, text: str, reply_markup=None, raw_kb: dict = None,
                 original_entities=None) -> bool:
    try:
        # Original Telegram entities take priority: same-looking premium emojis
        # can have different IDs, and each ID must stay attached to its position.
        if original_entities is not None:
            clean = text
            ents = original_entities
            api_entities = entities_to_api(ents)
        else:
            clean, ents = convert_premium_emojis(text)
            api_entities = entities_to_api(ents)

        payload = {"text": clean, "disable_web_page_preview": True}
        if api_entities:
            payload["entities"] = api_entities
        if raw_kb:
            payload["reply_markup"] = raw_kb
        elif reply_markup:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": b.text, "url": b.url} for b in row] for row in reply_markup.keyboard]}

        payload["chat_id"] = chat_id
        r = requests.post(f"{API_URL}/sendMessage", json=payload, timeout=20)
        try:
            result = r.json()
        except Exception:
            result = {}

        if r.ok and result.get("ok"):
            return True

        logger.warning("sendMessage API failed (%s): %s",
                       r.status_code, result.get("description", r.text[:500]))
        if raw_kb:
            return False

        if reply_markup:
            bot.send_message(chat_id, clean, entities=ents if ents else None,
                             reply_markup=reply_markup, disable_web_page_preview=True)
        else:
            bot.send_message(chat_id, clean, entities=ents if ents else None,
                             disable_web_page_preview=True)
        return True
    except Exception as e:
        logger.warning(f"send_premium {chat_id}: {e}")
        return False


def deliver_message(to_chat: int, msg: types.Message, raw_kb: dict = None) -> bool:
    try:
        caption = msg.caption or ""
        source_caption_entities = getattr(msg, "caption_entities", None)
        if source_caption_entities:
            clean_cap, cap_ents = caption, source_caption_entities
        else:
            clean_cap, cap_ents = convert_premium_emojis(caption)

        sent_msg = None
        if msg.photo:
            sent_msg = bot.send_photo(to_chat, msg.photo[-1].file_id, caption=clean_cap,
                                      caption_entities=cap_ents if cap_ents else None)
        elif msg.video:
            sent_msg = bot.send_video(to_chat, msg.video.file_id, caption=clean_cap,
                                      caption_entities=cap_ents if cap_ents else None,
                                      supports_streaming=True)
        elif msg.document:
            sent_msg = bot.send_document(to_chat, msg.document.file_id, caption=clean_cap,
                                         caption_entities=cap_ents if cap_ents else None)
        elif msg.voice:
            sent_msg = bot.send_voice(to_chat, msg.voice.file_id, caption=clean_cap,
                                      caption_entities=cap_ents if cap_ents else None)
        elif msg.audio:
            sent_msg = bot.send_audio(to_chat, msg.audio.file_id, caption=clean_cap,
                                      caption_entities=cap_ents if cap_ents else None)
        elif msg.animation:
            sent_msg = bot.send_animation(to_chat, msg.animation.file_id, caption=clean_cap,
                                          caption_entities=cap_ents if cap_ents else None)
        elif msg.sticker:
            sent_msg = bot.send_sticker(to_chat, msg.sticker.file_id)
        elif msg.text:
            source_entities = getattr(msg, "entities", None)
            return send_premium(to_chat, msg.text, raw_kb=raw_kb,
                                original_entities=source_entities if source_entities else None)

        if sent_msg and raw_kb:
            if not apply_raw_keyboard(to_chat, sent_msg.message_id, raw_kb):
                return False
        return True
    except Exception as e:
        logger.warning(f"deliver {to_chat}: {e}")
        return False


# ═════════════════════════════════════════════
# PANELS & MENUS
# ═════════════════════════════════════════════
def main_panel_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("📢 Broadcast", callback_data="menu_broadcast"),
        types.InlineKeyboardButton("💬 Personal DM", callback_data="menu_personal"),
    )
    kb.add(
        types.InlineKeyboardButton("⚙️ Join Content", callback_data="menu_joinmsg"),
        types.InlineKeyboardButton("📊 Stats", callback_data="menu_stats"),
    )
    kb.add(
        types.InlineKeyboardButton("🧠 Learn Emoji", callback_data="menu_learn"),
        types.InlineKeyboardButton("🧹 Clear Emojis", callback_data="menu_clear_emoji"),
    )
    kb.add(
        types.InlineKeyboardButton("⌨️ Bottom Buttons", callback_data="menu_bottom"),
        types.InlineKeyboardButton(f"📥 Pending ({len(data.get('pending_requests', []))})", callback_data="menu_pending"),
    )
    on = bool(data.get("auto_accept"))
    kb.add(
        types.InlineKeyboardButton(("🟢" if on else "⚪") + " Accept ON", callback_data="acc_on"),
        types.InlineKeyboardButton(("⚪" if on else "🔴") + " Accept OFF", callback_data="acc_off"),
    )
    return kb

def back_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="menu_main"))
    return kb

def cancel_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_chat"))
    return kb

def reply_user_kb(uid: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("↩️ Reply", callback_data=f"replyto_{uid}"))
    return kb

def show_main_panel(chat_id: int, edit_msg_id: int | None = None, name: str = "Admin"):
    txt = (
        f"╔════════════════════════╗\n"
        f"║  🤖 <b>CONTROL PANEL</b>  ║\n"
        f"╚════════════════════════╝\n\n"
        f"👑 Admin: <b>{name}</b>\n"
        f"👥 Users: <b>{len(data['users'])}</b>\n"
        f"📥 Requests: <b>{len(data['req_users'])}</b>\n"
        f"🧠 Emojis: <b>{len(data.get('premium_emoji_map', {}))}</b>\n"
        f"✅ Join Accept: <b>{'ON 🟢' if data.get('auto_accept') else 'OFF 🔴'}</b>\n"
        f"⏳ Pending: <b>{len(data.get('pending_requests', []))}</b>\n\n"
        f"<i>Button dabao, section khul jaayega</i>"
    )
    kb = main_panel_kb()
    if edit_msg_id:
        try:
            bot.edit_message_text(txt, chat_id, edit_msg_id, parse_mode="HTML", reply_markup=kb)
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)

def show_join_manager(chat_id: int, msg_id: int = None):
    contents = data.get("welcome_contents", [])
    txt = "⚙️ <b>JOIN CONTENT MANAGER</b>\n\n"
    
    kb = types.InlineKeyboardMarkup(row_width=1)
    
    if not contents:
        txt += "<i>abhi koi content add nahi kiya hai.</i>"
    else:
        for i, item in enumerate(contents):
            t = item.get("type")
            preview = item.get("content", "")[:20] if t == "text" else f"[{t.upper()}]"
            btn_count = len(item.get("buttons", []))
            txt += f"<b>{i+1}.</b> {preview} (🔘 {btn_count})\n"
            
            # Har content ke liye alag row me manage button aur delete button
            kb.row(
                types.InlineKeyboardButton(f"⚙️ Content {i+1}", callback_data=f"jmanage_{i}"),
                types.InlineKeyboardButton(f"🗑 Delete {i+1}", callback_data=f"jdel_{i}")
            )
            
    kb.add(types.InlineKeyboardButton("➕ Add New Content", callback_data="jadd"))
    kb.add(types.InlineKeyboardButton("⬅️ Back to Panel", callback_data="menu_main"))
    
    if msg_id:
        try: bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
        except: bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)
    else:
        bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)

# ═════════════════════════════════════════════
# START & CALLBACKS
# ═════════════════════════════════════════════

GREETING_TEMPLATE = "Hello {name} 👋𝗕𝗿𝗼𝘁𝗵𝗲𝗿 𝗔𝗮𝗽𝗸𝗮 𝗥𝗲𝗾𝘂𝗲𝘀𝘁 𝗔𝗽𝗽𝗿𝗼𝘃𝗮𝗹 𝗛𝗼 𝗚𝗮𝘆𝗮 𝗛𝗮𝗶𝗻 📌📌"


def user_display_name(user) -> str:
    """User ka Telegram profile name (first + last). Na ho to @username, warna 'Friend'."""
    parts = [getattr(user, "first_name", None), getattr(user, "last_name", None)]
    name = " ".join(p for p in parts if p).strip()
    if name:
        return name
    username = getattr(user, "username", None)
    return f"@{username}" if username else "Friend"


def current_labels() -> list:
    return [b.get("text") for b in data.get("bottom_buttons", []) if b.get("text")]


def has_style_extras(btns: list) -> bool:
    return any(b.get("color") or b.get("icon_custom_emoji_id") for b in btns)


def send_text_with_bottom_kb(chat_id: int, text: str, remove_if_empty: bool = False) -> bool:
    """Text bhejo aur usi message ke saath neeche wali keyboard attach karo.
    Color/icon reject hon to bina color/icon ke, wo bhi fail ho to sirf text."""
    btns = data.get("bottom_buttons") or []
    if btns:
        for styled in ([True, False] if has_style_extras(btns) else [False]):
            if send_premium(chat_id, text, raw_kb=build_reply_keyboard(btns, styled=styled)):
                return True
    elif remove_if_empty:
        # Admin ne buttons hata diye hon to user ki purani keyboard bhi hat jaye
        if send_premium(chat_id, text, raw_kb={"remove_keyboard": True}):
            return True
    return send_premium(chat_id, text)


def send_greeting(chat_id: int, name: str, remove_if_empty: bool = False) -> bool:
    """Welcome content se pehle auto greeting bhejo, user ke naam ke saath.
    Neeche wali keyboard isi greeting ke saath jaati hai."""
    return send_text_with_bottom_kb(chat_id, GREETING_TEMPLATE.format(name=name), remove_if_empty)


def send_welcome_contents(chat_id: int, only_indexes: list | None = None,
                          with_buttons: bool = True) -> bool:
    """Send saved welcome content, preserving exact premium-emoji IDs and offsets.

    only_indexes=None   -> saare contents bhejo
    only_indexes=[0,2]  -> sirf contents[0] aur contents[2] bhejo (0-based, is order me)
    with_buttons        -> False ho to content bina buttons ke jayega
    """
    contents = data.get("welcome_contents", [])
    if only_indexes is not None:
        contents = [contents[i] for i in only_indexes if 0 <= i < len(contents)]
    if not contents:
        return False

    sent_any = False
    media_methods = {
        "photo": ("sendPhoto", "photo"),
        "video": ("sendVideo", "video"),
        "document": ("sendDocument", "document"),
        "audio": ("sendAudio", "audio"),
        "voice": ("sendVoice", "voice"),
        "animation": ("sendAnimation", "animation"),
    }

    for item in contents:
        try:
            content_type = item.get("type", "text")
            content = item.get("content", "")
            caption = item.get("caption", "") or ""
            raw_kb = build_raw_keyboard(item.get("buttons", [])) if with_buttons else None

            if content_type == "text":
                ok = send_premium(chat_id, content, raw_kb=raw_kb)
                sent_any = sent_any or ok
                continue

            if content_type == "sticker":
                bot.send_sticker(chat_id, content)
                sent_any = True
                continue

            method_info = media_methods.get(content_type)
            if not method_info:
                logger.warning("Unknown welcome content type: %s", content_type)
                continue

            method, media_field = method_info

            # Prefer the exact entities captured from the admin's original
            # caption. This preserves duplicate-looking emojis with different IDs
            # and their exact positions instead of remapping by visible glyph.
            saved_entities = item.get("caption_entities")
            if saved_entities is None:
                _, converted_entities = convert_premium_emojis(caption)
                caption_entities = entities_to_api(converted_entities)
            else:
                caption_entities = saved_entities

            payload = {
                "chat_id": chat_id,
                media_field: content,
            }
            if caption:
                payload["caption"] = caption
            if caption_entities:
                payload["caption_entities"] = caption_entities
            if raw_kb:
                payload["reply_markup"] = raw_kb
            if content_type == "video":
                payload["supports_streaming"] = True

            response = requests.post(
                f"{API_URL}/{method}", json=payload, timeout=30
            )
            try:
                result = response.json()
            except Exception:
                result = {}

            if response.ok and result.get("ok"):
                sent_any = True
            else:
                logger.warning(
                    "Welcome %s failed (%s): %s",
                    content_type, response.status_code,
                    result.get("description", response.text[:500])
                )

        except Exception as e:
            logger.warning(
                "send_welcome_contents chat_id=%s type=%s: %s",
                chat_id, item.get("type"), e
            )

    return sent_any


# ═════════════════════════════════════════════
# JOIN REQUEST ACCEPT (ON/OFF) + PENDING
# ═════════════════════════════════════════════
esc = html.escape
pending_lock = threading.RLock()
bulk_lock = threading.Lock()
warned_keys: set = set()
GONE_ERRORS = ("USER_ALREADY_PARTICIPANT", "HIDE_REQUESTER_MISSING")


def notify(chat_id, text: str):
    try:
        bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception as e:
        logger.warning("notify %s: %s", chat_id, e)


def start_background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def warn_admins_once(key: str, text: str):
    if key in warned_keys:
        return
    warned_keys.add(key)
    for aid in ADMIN_IDS:
        notify(aid, text)


def remember_chat(chat):
    cid = str(chat.id)
    title = getattr(chat, "title", None) or getattr(chat, "username", None) or cid
    if data["req_chats"].get(cid) != title:
        data["req_chats"][cid] = title
        save_data()


def add_pending(chat_id, user_id: int, name: str, welcomed: bool = False):
    with pending_lock:
        for p in data["pending_requests"]:
            if p.get("user_id") == user_id and p.get("chat_id") == chat_id:
                if welcomed and not p.get("welcomed"):
                    p["welcomed"] = True
                    save_data()
                return
        data["pending_requests"].append(
            {"user_id": user_id, "chat_id": chat_id, "name": name, "welcomed": welcomed}
        )
        save_data()


def remove_pending(chat_id, user_id: int, save: bool = True):
    with pending_lock:
        before = len(data["pending_requests"])
        data["pending_requests"] = [
            p for p in data["pending_requests"]
            if not (p.get("user_id") == user_id and p.get("chat_id") == chat_id)
        ]
        if save and len(data["pending_requests"]) != before:
            save_data()


def approve_request(chat_id, user_id: int):
    """Join request approve karo. Returns (status, error):
    'ok'    -> approve ho gayi
    'gone'  -> request ab exist nahi karti (user pehle hi member hai / request wapas le li)
    'error' -> kuch aur galat (rights, network...)"""
    for attempt in range(3):
        try:
            bot.approve_chat_join_request(chat_id, user_id)
            return "ok", ""
        except ApiTelegramException as e:
            desc = str(getattr(e, "description", "") or e)
            if getattr(e, "error_code", None) == 429 and attempt < 2:
                wait = 5
                try:
                    wait = int(e.result_json.get("parameters", {}).get("retry_after", 5))
                except Exception:
                    pass
                time.sleep(min(wait, 60) + 1)
                continue
            if any(g in desc for g in GONE_ERRORS):
                return "gone", desc
            return "error", desc
        except Exception as e:
            return "error", str(e)
    return "error", "rate limited"


def accept_user(chat_id, user_id: int, name: str, user_chat_id=None) -> str:
    """Pehle greeting + content bhejo, phir request approve karo.
    (Telegram: user ko message bhejne ki permission join request ke 5 minute tak ya
    request process hone tak hi rehti hai, isliye approve SE PEHLE bhejte hain.)"""
    target = user_chat_id or user_id
    greeted = send_greeting(target, name)
    content_ok = send_welcome_contents(target)
    status, err = approve_request(chat_id, user_id)
    if status == "error":
        add_pending(chat_id, user_id, name, welcomed=bool(greeted or content_ok))
        warn_admins_once(
            "approve_fail",
            "⚠️ <b>Join request accept nahi ho payi.</b>\n"
            f"Error: <code>{esc(err)}</code>\n\n"
            "Bot ko channel me admin banao aur <b>Invite Users</b> (Add Members) permission do. "
            "Request pending list me save hai.",
        )
    else:
        remove_pending(chat_id, user_id)
    return status


def process_pending(notify_chat: int | None = None):
    """Pending list ke sabhi users ko content bhejo + accept karo."""
    if not bulk_lock.acquire(blocking=False):
        if notify_chat:
            notify(notify_chat, "⏳ Ek bulk process pehle se chal raha hai, thoda ruko.")
        return
    try:
        with pending_lock:
            items = list(data["pending_requests"])
        if not items:
            if notify_chat:
                notify(notify_chat, "ℹ️ Abhi koi pending request nahi hai.")
            return

        approved = delivered = gone = failed = 0
        last_err = ""
        for n, it in enumerate(items, 1):
            cid, uid = it.get("chat_id"), it.get("user_id")
            name = it.get("name") or "Friend"
            welcomed = False
            if not it.get("welcomed"):
                greeted = send_greeting(uid, name)
                content_ok = send_welcome_contents(uid)
                welcomed = bool(greeted or content_ok)
                if welcomed:
                    delivered += 1
            status, err = approve_request(cid, uid)
            if status == "ok":
                approved += 1
                remove_pending(cid, uid, save=False)
            elif status == "gone":
                gone += 1
                remove_pending(cid, uid, save=False)
            else:
                failed += 1
                last_err = err
                if welcomed:
                    it["welcomed"] = True
            if n % 25 == 0:
                save_data()
            time.sleep(0.05)
        save_data()

        if notify_chat:
            txt = (
                "✅ <b>Pending requests process ho gayi</b>\n\n"
                f"✔️ Accepted: <b>{approved}</b>\n"
                f"📩 Content gaya: <b>{delivered}</b>\n"
                f"ℹ️ Pehle se resolved: <b>{gone}</b>\n"
                f"❌ Failed: <b>{failed}</b>"
            )
            if failed and last_err:
                txt += f"\n<code>{esc(last_err)}</code>"
            if delivered < approved:
                txt += "\n\n<i>Kuch users ko content nahi ja paya: unhone bot start nahi kiya tha "
                txt += "(Telegram bina /start ke sirf 5 minute tak message bhejne deta hai).</i>"
            notify(notify_chat, txt)
    finally:
        bulk_lock.release()


def lookup_name(uid: int) -> str:
    try:
        ch = bot.get_chat(uid)
        name = " ".join(p for p in (getattr(ch, "first_name", None), getattr(ch, "last_name", None)) if p).strip()
        if name:
            return name
        if getattr(ch, "username", None):
            return "@" + ch.username
    except Exception:
        pass
    return "Friend"


def sweep_old_requests(notify_chat: int, channel):
    """Purani requests: bot ne jin users ko pehle dekha (req_users) unki pending request
    us channel me accept karo. Bot API pending list nahi deta, isliye har user try hota hai."""
    if not bulk_lock.acquire(blocking=False):
        notify(notify_chat, "⏳ Ek bulk process pehle se chal raha hai, thoda ruko.")
        return
    try:
        users = list(data.get("req_users", []))
        approved = delivered = skipped = failed = bad_streak = 0
        last_err = ""
        aborted = False
        for uid in users:
            status, err = approve_request(channel, uid)
            if status == "ok":
                bad_streak = 0
                approved += 1
                name = lookup_name(uid)
                greeted = send_greeting(uid, name)
                content_ok = send_welcome_contents(uid)
                if greeted or content_ok:
                    delivered += 1
                if isinstance(channel, int):
                    remove_pending(channel, uid, save=False)
            elif status == "gone":
                bad_streak = 0
                skipped += 1
            else:
                failed += 1
                last_err = err
                bad_streak += 1
                if approved == 0 and bad_streak >= 3:
                    aborted = True   # channel ID galat ya bot ke paas rights nahi
                    break
            time.sleep(0.05)
        save_data()

        if aborted:
            notify(
                notify_chat,
                "❌ <b>Rok diya</b>: pehle 3 try fail hue.\n"
                f"<code>{esc(last_err)}</code>\n\n"
                "Channel ID sahi hai? Bot us channel me admin hai aur <b>Invite Users</b> permission hai?",
            )
            return
        txt = (
            "✅ <b>Purani requests check ho gayi</b>\n\n"
            f"👥 Check kiye: <b>{len(users)}</b>\n"
            f"✔️ Accepted: <b>{approved}</b>\n"
            f"📩 Content gaya: <b>{delivered}</b>\n"
            f"➖ Koi pending request nahi mili: <b>{skipped}</b>\n"
            f"❌ Failed: <b>{failed}</b>"
        )
        if delivered < approved:
            txt += "\n\n<i>Jinhone bot start nahi kiya unhe content nahi ja sakta (Telegram ka 5 minute rule).</i>"
        notify(notify_chat, txt)
    finally:
        bulk_lock.release()


def handle_accept_toggle(c: types.CallbackQuery, want: bool):
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    name = c.from_user.first_name or "Admin"
    if bool(data.get("auto_accept")) == want:
        bot.answer_callback_query(c.id, "ℹ️ Pehle se " + ("ON" if want else "OFF") + " hai")
        return
    data["auto_accept"] = want
    save_data()
    bot.answer_callback_query(c.id, "✅ Accept ON ho gaya" if want else "⏸ Accept OFF ho gaya")
    show_main_panel(chat_id, edit_msg_id=msg_id, name=name)
    n = len(data.get("pending_requests", []))
    if want and n:
        notify(chat_id, f"⏳ {n} pending requests accept karke content bhej raha hu...")
        start_background(process_pending, chat_id)


# ═════════════════════════════════════════════
# PENDING / BOTTOM BUTTONS PANELS
# ═════════════════════════════════════════════
def edit_or_send(chat_id: int, msg_id: int | None, txt: str, kb=None):
    if msg_id:
        try:
            bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)


def known_channels_text() -> str:
    chats = data.get("req_chats", {})
    if not chats:
        return ""
    return "\n\n📣 <b>Known channels:</b>\n" + "\n".join(
        f"• {esc(str(t))} — <code>{cid}</code>" for cid, t in chats.items()
    )


def show_pending_manager(chat_id: int, msg_id: int | None = None):
    n = len(data.get("pending_requests", []))
    on = bool(data.get("auto_accept"))
    txt = (
        "📥 <b>PENDING REQUESTS</b>\n\n"
        f"✅ Auto Accept: <b>{'ON 🟢' if on else 'OFF 🔴'}</b>\n"
        f"⏳ Pending (jo bot ne dekhi): <b>{n}</b>\n\n"
        "• Accept OFF me aayi requests yahan jama hoti hain.\n"
        "• <b>Approve All Now</b>: sabko content bhejkar accept karta hai.\n"
        "• <b>Purani Requests</b>: jo requests bot ke paas save nahi thi unhe bhi accept karta hai "
        "(channel ID deni padti hai)."
    ) + known_channels_text()
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(f"✅ Approve All Now ({n})", callback_data="pend_approve"))
    kb.add(types.InlineKeyboardButton("🕘 Purani Requests Approve", callback_data="pend_old"))
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="menu_main"))
    edit_or_send(chat_id, msg_id, txt, kb)


def describe_button_target(b: dict) -> str:
    ids = button_content_ids(b)
    if ids:
        return "content " + ",".join(str(i) for i in ids)
    return b.get("url") or "-"


def show_bottom_manager(chat_id: int, msg_id: int | None = None):
    btns = data.get("bottom_buttons", [])
    txt = "⌨️ <b>BOTTOM BUTTONS</b>\n<i>(users ki chat me neeche wali keyboard)</i>\n\n"
    if not btns:
        txt += "<i>abhi koi button set nahi hai.</i>"
    else:
        for b in btns:
            txt += f"• <b>{esc(b['text'])}</b> → {esc(describe_button_target(b))} <i>(row {b.get('row', 0)})</i>\n"
    txt += (
        "\n\nℹ️ Naya keyboard users ko tab milta hai jab wo /start karein ya naya join request bhejein."
    )
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🔘 Set Buttons", callback_data="bb_set"))
    if btns:
        kb.add(types.InlineKeyboardButton("🗑 Clear All", callback_data="bb_clear"))
    kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="menu_main"))
    edit_or_send(chat_id, msg_id, txt, kb)


@bot.message_handler(commands=["start"])
def cmd_start(m: types.Message):
    add_user(m.from_user.id)
    if is_admin(m.from_user.id):
        states.pop(m.from_user.id, None)
        show_main_panel(m.chat.id, name=m.from_user.first_name or "Admin")
    else:
        # Manual /start par bhi wahi configured welcome contents bhejo
        # jo channel join request par bheje jaate hain.
        # Sabse pehle auto greeting (user ke naam ke saath) jayegi.
        send_greeting(m.chat.id, user_display_name(m.from_user), remove_if_empty=True)
        if not send_welcome_contents(m.chat.id):
            send_premium(m.chat.id, "hello! aap yahan message kar sakte ho, admin tak pahunchega. 🙂")

def handle_content_button(c: types.CallbackQuery):
    """Kisi bhi user ke liye: button dabane par Join Content #N usko bot me bhejo."""
    raw = c.data.split("_", 1)[1] if c.data and "_" in c.data else ""
    ids = parse_content_ids(raw) or []          # "1" ya "1-2" ya "1,3"
    contents = data.get("welcome_contents", [])
    idxs = [i - 1 for i in ids if 1 <= i <= len(contents)]
    if not idxs:
        try: bot.answer_callback_query(c.id, "❌ ye content ab available nahi hai", show_alert=True)
        except Exception: pass
        return

    try: bot.answer_callback_query(c.id)
    except Exception: pass
    add_user(c.from_user.id)
    # Button dabane par aaya content bina buttons ke jayega.
    send_welcome_contents(c.from_user.id, only_indexes=idxs, with_buttons=False)


@bot.callback_query_handler(func=lambda c: True)
def on_callback(c: types.CallbackQuery):
    uid = c.from_user.id
    # Content button (sendc_N) sabke liye chalega, admin panel buttons sirf admin ke liye.
    if c.data and c.data.startswith("sendc_"):
        handle_content_button(c)
        return
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "❌ sirf admin", show_alert=True)
        return
    cb = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id

    # Accept ON/OFF apna toast khud dikhata hai
    if cb in ("acc_on", "acc_off"):
        handle_accept_toggle(c, cb == "acc_on")
        return

    bot.answer_callback_query(c.id)

    if cb == "cancel_chat":
        st = states.pop(uid, {})
        if st.get("mode") == "personal_msg" and st.get("target"):
            target = st["target"]
            for aid in ADMIN_IDS:
                if (aid, target) in notified_users:
                    notified_users.remove((aid, target))
        try: bot.edit_message_text("❌ chat closed.", chat_id, msg_id)
        except: pass
        show_main_panel(chat_id, name=c.from_user.first_name or "Admin")
        return

    if cb == "menu_main":
        states.pop(uid, None)
        show_main_panel(chat_id, edit_msg_id=msg_id, name=c.from_user.first_name or "Admin")
        return

    # ── JOIN CONTENT MANAGER ──
    if cb == "menu_joinmsg":
        show_join_manager(chat_id, msg_id)
        return
        
    if cb == "jadd":
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("📝 Text", callback_data="jadd_text"),
            types.InlineKeyboardButton("📁 Media", callback_data="jadd_media")
        )
        kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="menu_joinmsg"))
        try: bot.edit_message_text("➕ <b>Naya Content Add Karein</b>\n\nKaunsa type add karna hai?", chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
        except: bot.send_message(chat_id, "➕ <b>Naya Content Add Karein</b>\n\nKaunsa type add karna hai?", parse_mode="HTML", reply_markup=kb)
        return
        
    if cb == "jadd_text":
        states[uid] = {"mode": "jadd_text"}
        try: bot.edit_message_text("📝 Apna text message bhejein.\n\n(yeh content add ho jayega)", chat_id, msg_id, reply_markup=cancel_kb())
        except: bot.send_message(chat_id, "📝 Apna text message bhejein.", reply_markup=cancel_kb())
        return
        
    if cb == "jadd_media":
        states[uid] = {"mode": "jadd_media"}
        try: bot.edit_message_text("📁 Apni file/photo/video bhejein.\n\nCaption bhi de sakte hain.", chat_id, msg_id, reply_markup=cancel_kb())
        except: bot.send_message(chat_id, "📁 Apni file/photo/video bhejein.", reply_markup=cancel_kb())
        return
        
    if cb.startswith("jdel_"):
        idx = int(cb.split("_")[1])
        contents = data.get("welcome_contents", [])
        if 0 <= idx < len(contents):
            contents.pop(idx)
            save_data()
        show_join_manager(chat_id, msg_id)
        return

    if cb.startswith("jmanage_"):
        idx = int(cb.split("_")[1])
        contents = data.get("welcome_contents", [])
        if 0 <= idx < len(contents):
            item = contents[idx]
            btn_count = len(item.get("buttons", []))
            txt = f"⚙️ <b>MANAGE CONTENT #{idx+1}</b>\n\n"
            txt += f"Type: {item['type'].upper()}\n"
            if item['type'] == 'text': txt += f"Text: {item['content'][:50]}...\n"
            else: txt += f"Caption: {item.get('caption', 'None')}\n"
            txt += f"🔘 Buttons: {btn_count}"
            
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("🔘 Set Buttons", callback_data=f"jbtn_{idx}"))
            kb.add(types.InlineKeyboardButton("🗑 Delete This", callback_data=f"jdel_{idx}"))
            kb.add(types.InlineKeyboardButton("⬅️ Back", callback_data="menu_joinmsg"))
            
            try: bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
            except: bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)
        return

    if cb.startswith("jbtn_"):
        idx = int(cb.split("_")[1])
        states[uid] = {"mode": "jbtn_input", "target": idx}
        txt = (
            f"🔘 <b>Set Buttons for Content #{idx+1}</b>\n\n"
            "format:\n"
            "<code>Text 1 | https://url1.com/blue/row:1\n"
            "Text 2 | https://url2.com/green/row:2\n"
            "Text 3 | https://url3.com/red/row:3</code>\n\n"
            "• har button ka alag <b>row</b> number do to sab alag line me aayenge\n"
            "• same row number do to side-by-side aayenge\n"
            "• row na likho to bhi har button alag line me aayega\n"
            "• color optional hai: blue / green / red\n\n"
            "📩 <b>Content button:</b> URL ki jagah content number likho (jaise <code>1</code>), "
            "to button dabane par wo content user ko bot me aa jayega.\n"
            "<code>Check now 🚀 | 1 /green/row:1</code>\n"
            "(number wahi hai jo Join Content list me 1., 2. likha hota hai)"
        )
        try: bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=cancel_kb())
        except: bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=cancel_kb())
        return

    # ── PENDING REQUESTS ──
    if cb == "menu_pending":
        show_pending_manager(chat_id, msg_id)
        return

    if cb == "pend_approve":
        n = len(data.get("pending_requests", []))
        if not n:
            notify(chat_id, "ℹ️ Abhi koi pending request nahi hai.")
            return
        notify(chat_id, f"⏳ {n} requests accept karke content bhej raha hu...")
        start_background(process_pending, chat_id)
        return

    if cb == "pend_old":
        states[uid] = {"mode": "sweep_wait_chat"}
        txt = (
            "🕘 <b>PURANI REQUESTS</b>\n\n"
            "Channel ka ID (jaise <code>-1001234567890</code>) ya @username bhejo.\n"
            f"Bot jin <b>{len(data.get('req_users', []))}</b> users ko pehle dekh chuka hai, "
            "unki pending request us channel me accept karega aur content bhejega."
        ) + known_channels_text()
        edit_or_send(chat_id, msg_id, txt, cancel_kb())
        return

    # ── BOTTOM BUTTONS ──
    if cb == "menu_bottom":
        show_bottom_manager(chat_id, msg_id)
        return

    if cb == "bb_set":
        states[uid] = {"mode": "bb_input"}
        txt = (
            "⌨️ <b>Bottom Buttons set karo</b>\n\n"
            "Har line ek button:\n"
            "<code>24/7 SUPPORT | https://t.me/+AbCdEfGh /green/row:1\n"
            "Offer 🎁 | 1 /blue/row:2\n"
            "More | 1-2 /red/row:2</code>\n\n"
            "• URL likha to user ko link wala button milega (Telegram neeche wale button se seedha "
            "link nahi khol sakta, isliye bot ek button bhejta hai)\n"
            "• URL ki jagah content number (<code>1</code>, <code>1-2</code>, <code>1,3</code>) "
            "likha to wo content chat me aa jayega\n"
            "• row aur color optional hain (pehle jaise)\n"
            "• max 10 buttons. Purane buttons replace ho jayenge."
        )
        edit_or_send(chat_id, msg_id, txt, cancel_kb())
        return

    if cb == "bb_clear":
        data["bottom_buttons"] = []
        save_data()
        show_bottom_manager(chat_id, msg_id)
        return

    # (BROADCAST & OTHER PANELS remain same)
    if cb == "menu_broadcast":
        states[uid] = {"mode": "broadcast_wait_msg"}
        txt = (
            "📢 <b>BROADCAST</b>\n\n"
            "Jis message ko sab users ko bhejna hai, wahi message yahan bhej de."
        )
        try: bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=back_kb())
        except: bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=back_kb())
        return

    if cb == "bc_with_buttons":
        st = states.get(uid, {})
        if st.get("mode") == "broadcast_buttons_wait":
            st["mode"] = "broadcast_buttons_input"
            states[uid] = st
            try: bot.edit_message_text("🔘 Buttons bhejein (format: Text | url ya content number /color/row:X)", chat_id, msg_id, reply_markup=cancel_kb())
            except: bot.send_message(chat_id, "🔘 Buttons bhejein", reply_markup=cancel_kb())
        return

    if cb == "bc_no_buttons":
        st = states.get(uid, {})
        if st.get("mode") == "broadcast_buttons_wait":
            saved_msg = st.get("saved_msg")
            states.pop(uid, None)
            if saved_msg: do_broadcast(uid, chat_id, saved_msg, [])
        return

    if cb == "menu_personal":
        states[uid] = {"mode": "personal_waitid"}
        try: bot.edit_message_text("💬 User ID bhejein jisko DM karna hai.", chat_id, msg_id, reply_markup=back_kb())
        except: bot.send_message(chat_id, "💬 User ID bhejein.", reply_markup=back_kb())
        return

    if cb.startswith("replyto_"):
        target = int(cb.split("_", 1)[1])
        states[uid] = {"mode": "personal_msg", "target": target}
        try: bot.edit_message_text(f"↩️ REPLY MODE ON\nUser: {target}", chat_id, msg_id, reply_markup=cancel_kb())
        except: bot.send_message(chat_id, f"↩️ REPLY MODE ON\nUser: {target}", reply_markup=cancel_kb())
        return

    if cb == "menu_stats":
        txt = (
            f"📊 users: {len(data['users'])}\n📥 requests: {len(data['req_users'])}\n"
            f"🧠 emojis: {len(data.get('premium_emoji_map', {}))}\n"
            f"✅ join accept: {'ON' if data.get('auto_accept') else 'OFF'}\n"
            f"⏳ pending: {len(data.get('pending_requests', []))}\n"
            f"⌨️ bottom buttons: {len(data.get('bottom_buttons', []))}"
        )
        try: bot.edit_message_text(txt, chat_id, msg_id, reply_markup=back_kb())
        except: bot.send_message(chat_id, txt, reply_markup=back_kb())
        return
        
    if cb == "menu_learn":
        states[uid] = {"mode": "learn_emoji"}
        try: bot.edit_message_text("🧠 Premium emojis bhejein, main ID nikal lunga.", chat_id, msg_id, reply_markup=cancel_kb())
        except: bot.send_message(chat_id, "🧠 Premium emojis bhejein.", reply_markup=cancel_kb())
        return

    if cb == "menu_clear_emoji":
        data["premium_emoji_map"] = {}
        save_data()
        try: bot.edit_message_text("✅ saare emojis clear ho gaye.", chat_id, msg_id, reply_markup=back_kb())
        except: bot.send_message(chat_id, "✅ saare emojis clear ho gaye.", reply_markup=back_kb())
        return

# ═════════════════════════════════════════════
# BROADCAST EXECUTOR
# ═════════════════════════════════════════════
def do_broadcast(admin_uid: int, chat_id: int, saved_msg: types.Message, btns: list):
    raw_kb = build_raw_keyboard(btns)
    users = list(data["users"])
    send_premium(chat_id, f"📢 broadcasting to {len(users)} users...")
    sent = failed = 0
    for u in users:
        if deliver_message(u, saved_msg, raw_kb=raw_kb): sent += 1
        else: failed += 1
    send_premium(chat_id, f"✅ sent: {sent}\n❌ failed: {failed}")
    show_main_panel(chat_id, name="Admin")

# ═════════════════════════════════════════════
# ADMIN STATE HANDLER
# ═════════════════════════════════════════════
@bot.message_handler(
    content_types=["text", "photo", "video", "document", "voice", "audio", "sticker", "animation"],
    func=lambda m: is_admin(m.from_user.id) and m.from_user.id in states
)
def admin_state_handler(m: types.Message):
    uid = m.from_user.id
    st = states.get(uid, {})
    mode = st.get("mode")

    if mode == "jadd_text":
        data["welcome_contents"].append({"type": "text", "content": m.text.strip(), "caption": "", "buttons": []})
        save_data()
        states.pop(uid, None)
        show_join_manager(m.chat.id)
        return
        
    if mode == "jadd_media":
        mtype, file_id = None, None
        if m.photo: mtype, file_id = "photo", m.photo[-1].file_id
        elif m.video: mtype, file_id = "video", m.video.file_id
        elif m.document: mtype, file_id = "document", m.document.file_id
        elif m.audio: mtype, file_id = "audio", m.audio.file_id
        elif m.voice: mtype, file_id = "voice", m.voice.file_id
        
        if not file_id:
            send_premium(m.chat.id, "❌ koi valid media nahi mila.")
            return
            
        # Store Telegram's original caption entities, including each exact
        # custom_emoji_id and UTF-16 offset. Do not infer IDs from emoji glyphs.
        original_caption_entities = entities_to_api(
            getattr(m, "caption_entities", None)
        )
        data["welcome_contents"].append({
            "type": mtype,
            "content": file_id,
            "caption": m.caption or "",
            "caption_entities": original_caption_entities,
            "buttons": []
        })
        save_data()
        states.pop(uid, None)
        show_join_manager(m.chat.id)
        return
        
    if mode == "jbtn_input":
        idx = st.get("target")
        btns = parse_buttons(m.text or "")
        if not btns:
            send_premium(m.chat.id, "❌ koi valid button nahi mila.")
            return
        if 0 <= idx < len(data["welcome_contents"]):
            data["welcome_contents"][idx]["buttons"] = btns
            save_data()
        states.pop(uid, None)
        show_join_manager(m.chat.id)
        return

    if mode == "bb_input":
        btns = parse_buttons(m.text or "")
        if not btns:
            send_premium(m.chat.id, "❌ koi valid button nahi mila. Format: Text | url ya content number /color/row:X")
            return
        data["bottom_buttons"] = btns
        seen = data.setdefault("bottom_labels_seen", [])
        for b in btns:
            if b["text"] not in seen:
                seen.append(b["text"])
        del seen[:-200]
        save_data()
        states.pop(uid, None)
        show_bottom_manager(m.chat.id)
        return

    if mode == "sweep_wait_chat":
        raw = (m.text or "").strip()
        if re.fullmatch(r"-?\d{5,}", raw):
            target = int(raw)
        elif re.fullmatch(r"@\w{4,}", raw):
            target = raw
        else:
            send_premium(m.chat.id, "❌ channel ID (jaise -1001234567890) ya @username bhejo.")
            return
        states.pop(uid, None)
        notify(m.chat.id, f"⏳ {len(data.get('req_users', []))} purane users check kar raha hu...")
        start_background(sweep_old_requests, m.chat.id, target)
        return

    if mode == "personal_waitid":
        if not m.text or not m.text.strip().isdigit():
            send_premium(m.chat.id, "❌ user_id number hona chahiye")
            return
        target = int(m.text.strip())
        states[uid] = {"mode": "personal_msg", "target": target}
        send_premium(m.chat.id, f"↩️ REPLY MODE ON. User: {target}")
        return

    if mode == "personal_msg":
        target = st.get("target")
        if target: deliver_message(target, m)
        return

    if mode == "broadcast_wait_msg":
        states[uid] = {"mode": "broadcast_buttons_wait", "saved_msg": m}
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(types.InlineKeyboardButton("🔘 Haan", callback_data="bc_with_buttons"), types.InlineKeyboardButton("⏭️ Nahi", callback_data="bc_no_buttons"))
        bot.send_message(m.chat.id, "is message ke saath buttons lagane hain?", reply_markup=kb)
        return

    if mode == "broadcast_buttons_input":
        saved_msg = st.get("saved_msg")
        btns = parse_buttons(m.text or "")
        states.pop(uid, None)
        if saved_msg: do_broadcast(uid, m.chat.id, saved_msg, btns)
        return

    if mode == "learn_emoji":
        learned = 0
        for ent in m.entities or []:
            if ent.type == "custom_emoji":
                start, length = ent.offset * 2, ent.length * 2
                emoji_char = m.text.encode('utf-16-le')[start:start+length].decode('utf-16-le')
                if emoji_char not in data["premium_emoji_map"]: data["premium_emoji_map"][emoji_char] = []
                if ent.custom_emoji_id not in data["premium_emoji_map"][emoji_char]: data["premium_emoji_map"][emoji_char].append(ent.custom_emoji_id)
                learned += 1
        if learned: save_data(); send_premium(m.chat.id, f"✅ {learned} emojis learned.")
        else: send_premium(m.chat.id, "❌ koi premium emoji nahi mila.")

# ═════════════════════════════════════════════
# JOIN REQUEST & USER MESSAGES
# ═════════════════════════════════════════════
@bot.chat_join_request_handler()
def on_join_request(req: types.ChatJoinRequest):
    uid = req.from_user.id
    chat_id = req.chat.id
    add_req_user(uid)
    try:
        remember_chat(req.chat)
    except Exception as e:
        logger.warning("remember_chat: %s", e)
    name = user_display_name(req.from_user)

    if data.get("auto_accept"):
        # ON: greeting + content bhejo, phir accept karo
        accept_user(chat_id, uid, name, user_chat_id=getattr(req, "user_chat_id", None))
    else:
        # OFF: request pending me save, ON karte hi accept + content jayega
        add_pending(chat_id, uid, name)


def _is_bottom_press(m: types.Message) -> bool:
    try:
        if not m.text or is_admin(m.from_user.id):
            return False
        t = m.text.strip()
        return t in current_labels() or t in data.get("bottom_labels_seen", [])
    except Exception:
        return False


@bot.message_handler(content_types=["text"], func=_is_bottom_press)
def on_bottom_button(m: types.Message):
    """User ne neeche wali keyboard ka button dabaya."""
    add_user(m.from_user.id)
    t = m.text.strip()
    btn = next((b for b in data.get("bottom_buttons", []) if b.get("text") == t), None)
    if btn is None:
        # Purani keyboard ka hata hua button: nayi keyboard (ya khali) bhej do
        send_text_with_bottom_kb(m.chat.id, "⚠️ Menu update ho gaya hai, naya menu neeche hai 👇",
                                 remove_if_empty=True)
        return

    ids = button_content_ids(btn)
    if ids:
        contents = data.get("welcome_contents", [])
        idxs = [i - 1 for i in ids if 1 <= i <= len(contents)]
        if not idxs or not send_welcome_contents(m.chat.id, only_indexes=idxs, with_buttons=False):
            send_premium(m.chat.id, "❌ ye content abhi available nahi hai.")
        return

    if btn.get("url"):
        # Reply keyboard se seedha link nahi khul sakta: ek inline URL button bhejo
        styled = build_raw_keyboard([{**btn, "row": 0}])
        plain = build_raw_keyboard([{**btn, "row": 0, "color": None, "icon_custom_emoji_id": None}])
        if not send_premium(m.chat.id, "👇 Neeche button dabao", raw_kb=styled):
            send_premium(m.chat.id, "👇 Neeche button dabao", raw_kb=plain)

@bot.message_handler(
    content_types=["text", "photo", "video", "document", "voice", "audio", "sticker", "animation"],
    func=lambda m: not is_admin(m.from_user.id)
)
def user_to_admin(m: types.Message):
    add_user(m.from_user.id)
    u = m.from_user
    for aid in ADMIN_IDS:
        try:
            admin_state = states.get(aid, {})
            if admin_state.get("mode") == "personal_msg" and admin_state.get("target") != u.id:
                bot.forward_message(aid, m.chat.id, m.message_id)
                continue
                
            if (aid, u.id) not in notified_users:
                header = f"📨 <b>NEW MESSAGE</b>\n👤 {u.first_name or ''}{(' @' + u.username) if u.username else ''}\n🆔 <code>{u.id}</code>"
                bot.send_message(aid, header, parse_mode="HTML")
                notified_users.add((aid, u.id))
            
            bot.forward_message(aid, m.chat.id, m.message_id)
            bot.send_message(aid, "⬆️ reply karne ke liye:", reply_markup=reply_user_kb(u.id))
        except Exception as e:
            logger.warning(f"admin fwd {aid}: {e}")

# ═════════════════════════════════════════════
# RENDER keep-alive
# ═════════════════════════════════════════════
flask_app = Flask(__name__)

@flask_app.route("/")
def home(): return "ok"

def run_web():
    port = int(os.environ.get("PORT", 8000))
    flask_app.run("0.0.0.0", port=port)

if __name__ == "__main__":
    logger.info("starting...")
    threading.Thread(target=run_web, daemon=True).start()
    try: bot.get_me()
    except Exception as e: logger.error(e)
    bot.infinity_polling(timeout=20, long_polling_timeout=10)
