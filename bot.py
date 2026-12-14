import os
import json
import logging
import threading
import random
import re
import requests
from flask import Flask
import telebot
from telebot import types
from telebot.types import MessageEntity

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
                        d[k] = v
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
def parse_buttons(text: str) -> list:
    """Parse button lines: Text | URL/color/row:N (or URL/row:N/color)."""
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
        content_no = None
        if re.fullmatch(r"\d+", url):
            # URL ki jagah number (jaise 1) = "content #1 bhejo" wala button
            content_no = int(url)
            if content_no < 1:
                continue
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
            "url": url if content_no is None else None,
            "content_no": content_no,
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
        if b.get("content_no"):
            # Content button: dabane par wo content user ko bot me bheja jayega
            item = {"text": b["text"], "callback_data": f"sendc_{int(b['content_no'])}"}
        else:
            item = {"text": b["text"], "url": b["url"]}
        if b.get("color"):
            item["style"] = b["color"]
        if b.get("icon_custom_emoji_id"):
            item["icon_custom_emoji_id"] = str(b["icon_custom_emoji_id"])
        rows[r].append(item)
    keyboard = [rows[k] for k in sorted(rows.keys())]
    return {"inline_keyboard": keyboard}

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
        f"🧠 Emojis: <b>{len(data.get('premium_emoji_map', {}))}</b>\n\n"
        f"<i>Button dabao, section khul jaayega</i>"
    )
    kb = main_panel_kb()
    if edit_msg_id:
        try:
            bot.edit_message_text(txt, chat_id, edit_msg_id, parse_mode="HTML", reply_markup=kb)
            return
        except Exception: pass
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


def send_greeting(chat_id: int, user) -> bool:
    """Welcome content se pehle auto greeting bhejo, user ke naam ke saath."""
    return send_premium(chat_id, GREETING_TEMPLATE.format(name=user_display_name(user)))


def send_welcome_contents(chat_id: int, only_index: int | None = None,
                          with_buttons: bool = True) -> bool:
    """Send saved welcome content, preserving exact premium-emoji IDs and offsets.

    only_index=None  -> saare contents bhejo
    only_index=N     -> sirf contents[N] bhejo (content button ke liye, 0-based)
    with_buttons     -> False ho to content bina buttons ke jayega
    """
    contents = data.get("welcome_contents", [])
    if only_index is not None:
        contents = [contents[only_index]] if 0 <= only_index < len(contents) else []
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
        send_greeting(m.chat.id, m.from_user)
        if not send_welcome_contents(m.chat.id):
            send_premium(m.chat.id, "hello! aap yahan message kar sakte ho, admin tak pahunchega. 🙂")

def handle_content_button(c: types.CallbackQuery):
    """Kisi bhi user ke liye: button dabane par Join Content #N usko bot me bhejo."""
    try:
        idx = int(c.data.split("_", 1)[1]) - 1
    except (ValueError, IndexError):
        idx = -1

    contents = data.get("welcome_contents", [])
    if not (0 <= idx < len(contents)):
        try: bot.answer_callback_query(c.id, "❌ ye content ab available nahi hai", show_alert=True)
        except Exception: pass
        return

    try: bot.answer_callback_query(c.id)
    except Exception: pass
    add_user(c.from_user.id)
    # Button dabane par aaya content bina buttons ke jayega.
    send_welcome_contents(c.from_user.id, only_index=idx, with_buttons=False)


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
        txt = f"📊 users: {len(data['users'])}\n📥 requests: {len(data['req_users'])}\n🧠 emojis: {len(data.get('premium_emoji_map', {}))}"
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
    add_req_user(uid)
    send_greeting(uid, req.from_user)  # sabse pehle greeting
    send_welcome_contents(uid)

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
