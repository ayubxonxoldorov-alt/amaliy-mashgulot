import logging
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager

import telebot
from dotenv import load_dotenv
from flask import Flask, request, abort
from telebot.types import (
    Message, CallbackQuery, InlineQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineQueryResultArticle, InputTextMessageContent,
)

load_dotenv()

# ═══════════════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN")
ADMIN_IDS = list(map(int, os.getenv("ADMIN_IDS", "123456789").split(",")))
CHANNEL_ID = os.getenv("CHANNEL_ID", "@your_channel")
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "https://t.me/your_channel")
SUB_CHANNEL = os.getenv("SUB_CHANNEL", "@your_sub_channel")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "https://your-app.onrender.com")
PORT = int(os.getenv("PORT", 5000))
DB_PATH = os.getenv("DB_PATH", "kino.db")

ITEMS_PER_PAGE = 8
TOP_LIMIT = 10
HISTORY_LIMIT = 20

GENRES = [
    "🎭 Drama", "😂 Komediya", "🎬 Triller", "💥 Aksion",
    "🧪 Fantastika", "👻 Dahshat", "💕 Melodrama", "🕵️ Detektiv",
    "🏹 Sarguzasht", "🎪 Animatsiya", "📚 Tarixiy", "🥊 Sport",
]

WELCOME_MSG = """🎬 <b>Kino Botga Xush Kelibsiz!</b>

Minglab filmlar bir joyda — izlang, tomosha qiling, saqlang!

🔍 Kino kodi yoki nomini yozing
📂 Janr bo'yicha tanlang
🏆 Top va yangi kinolarni ko'ring"""

NOT_SUBSCRIBED_MSG = """⚠️ <b>Botdan foydalanish uchun kanalga obuna bo'ling!</b>

📢 Kanal: {channel}

Obuna bo'lgach, quyidagi tugmani bosing."""

MOVIE_CAPTION = """🎬 <b>{title}</b>  {year}

🌍 Til: {language}
🎭 Janr: {genre}
⭐️ Reyting: {rating}/10  ({views} ko'rishlar)
📝 {description}

🔗 Kod: <code>{code}</code>"""


# ═══════════════════════════════════════════════════════════════════
#  DATABASE (Thread-safe Context Manager)
# ═══════════════════════════════════════════════════════════════════
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS movies (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            code         TEXT UNIQUE NOT NULL,
            title        TEXT NOT NULL,
            year         TEXT DEFAULT '',
            language     TEXT DEFAULT 'O''zbek',
            genre        TEXT DEFAULT '',
            description  TEXT DEFAULT '',
            file_id      TEXT NOT NULL,
            message_id   INTEGER DEFAULT 0,
            rating       REAL DEFAULT 0.0,
            rating_count INTEGER DEFAULT 0,
            views        INTEGER DEFAULT 0,
            is_active    INTEGER DEFAULT 1,
            added_at     TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS users (
            user_id   INTEGER PRIMARY KEY,
            username  TEXT DEFAULT '',
            full_name TEXT DEFAULT '',
            is_banned INTEGER DEFAULT 0,
            is_verified INTEGER DEFAULT 0,
            joined_at TEXT DEFAULT (datetime('now')),
            last_seen TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS history (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            movie_id   INTEGER NOT NULL,
            watched_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS favorites (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER NOT NULL,
            movie_id INTEGER NOT NULL,
            saved_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, movie_id)
        );
        CREATE TABLE IF NOT EXISTS ratings (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER NOT NULL,
            movie_id INTEGER NOT NULL,
            score    INTEGER NOT NULL,
            UNIQUE(user_id, movie_id)
        );
        CREATE INDEX IF NOT EXISTS idx_movies_code  ON movies(code);
        CREATE INDEX IF NOT EXISTS idx_movies_genre ON movies(genre);
        CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id);
        CREATE INDEX IF NOT EXISTS idx_favs_user    ON favorites(user_id);
        """)


# ── Users ──────────────────────────────────────────────────────────
def upsert_user(user_id, username, full_name):
    with get_db() as db:
        db.execute("""
            INSERT INTO users(user_id,username,full_name) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                full_name=excluded.full_name,
                last_seen=datetime('now')
        """, (user_id, username or "", full_name or ""))


def get_user(user_id):
    with get_db() as db:
        return db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def db_is_banned(user_id):
    with get_db() as db:
        row = db.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row["is_banned"])


def set_verified(user_id):
    with get_db() as db:
        db.execute("UPDATE users SET is_verified=1 WHERE user_id=?", (user_id,))


def is_verified(user_id):
    with get_db() as db:
        row = db.execute("SELECT is_verified FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row["is_verified"])


def ban_user(user_id):
    with get_db() as db:
        db.execute("UPDATE users SET is_banned=1 WHERE user_id=?", (user_id,))


def unban_user(user_id):
    with get_db() as db:
        db.execute("UPDATE users SET is_banned=0 WHERE user_id=?", (user_id,))


def get_all_user_ids():
    with get_db() as db:
        return [r["user_id"] for r in db.execute("SELECT user_id FROM users WHERE is_banned=0").fetchall()]


def get_user_stats():
    with get_db() as db:
        return {
            "total": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "banned": db.execute("SELECT COUNT(*) FROM users WHERE is_banned=1").fetchone()[0],
            "today": db.execute("SELECT COUNT(*) FROM users WHERE date(last_seen)=date('now')").fetchone()[0],
        }


def get_user_by_username(username):
    with get_db() as db:
        return db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


# ── Movies ─────────────────────────────────────────────────────────
def add_movie(code, title, year, language, genre, description, file_id, message_id=0):
    with get_db() as db:
        db.execute("""
            INSERT INTO movies(code,title,year,language,genre,description,file_id,message_id)
            VALUES(?,?,?,?,?,?,?,?)
        """, (code, title, year, language, genre, description, file_id, message_id))


def get_movie_by_code(code):
    with get_db() as db:
        return db.execute("SELECT * FROM movies WHERE code=? AND is_active=1", (code,)).fetchone()


def get_movie_by_id(movie_id):
    with get_db() as db:
        return db.execute("SELECT * FROM movies WHERE id=? AND is_active=1", (movie_id,)).fetchone()


def search_movies(query, limit=10):
    q = f"%{query}%"
    with get_db() as db:
        return db.execute("""
            SELECT * FROM movies WHERE is_active=1 AND (title LIKE ? OR code LIKE ?)
            ORDER BY views DESC LIMIT ?
        """, (q, q, limit)).fetchall()


def get_movies_by_genre(genre, offset=0, limit=8):
    with get_db() as db:
        return db.execute("""
            SELECT * FROM movies WHERE is_active=1 AND genre=?
            ORDER BY added_at DESC LIMIT ? OFFSET ?
        """, (genre, limit, offset)).fetchall()


def count_movies_by_genre(genre):
    with get_db() as db:
        return db.execute("SELECT COUNT(*) FROM movies WHERE is_active=1 AND genre=?", (genre,)).fetchone()[0]


def get_top_movies(limit=10):
    with get_db() as db:
        return db.execute("""
            SELECT * FROM movies WHERE is_active=1 AND rating_count>0
            ORDER BY rating DESC, views DESC LIMIT ?
        """, (limit,)).fetchall()


def get_new_movies(limit=10):
    with get_db() as db:
        return db.execute(
            "SELECT * FROM movies WHERE is_active=1 ORDER BY added_at DESC LIMIT ?", (limit,)
        ).fetchall()


def get_all_movies(offset=0, limit=8):
    with get_db() as db:
        return db.execute(
            "SELECT * FROM movies WHERE is_active=1 ORDER BY added_at DESC LIMIT ? OFFSET ?",
            (limit, offset)
        ).fetchall()


def count_all_movies():
    with get_db() as db:
        return db.execute("SELECT COUNT(*) FROM movies WHERE is_active=1").fetchone()[0]


def increment_views(movie_id):
    with get_db() as db:
        db.execute("UPDATE movies SET views=views+1 WHERE id=?", (movie_id,))


def delete_movie(code):
    with get_db() as db:
        db.execute("UPDATE movies SET is_active=0 WHERE code=?", (code,))


def get_movie_stats():
    with get_db() as db:
        return {
            "total": db.execute("SELECT COUNT(*) FROM movies WHERE is_active=1").fetchone()[0],
            "views": db.execute("SELECT SUM(views) FROM movies WHERE is_active=1").fetchone()[0] or 0,
        }


# ── History ────────────────────────────────────────────────────────
def add_history(user_id, movie_id):
    with get_db() as db:
        db.execute("DELETE FROM history WHERE user_id=? AND movie_id=?", (user_id, movie_id))
        db.execute("INSERT INTO history(user_id,movie_id) VALUES(?,?)", (user_id, movie_id))
        db.execute("""
            DELETE FROM history
            WHERE user_id=? AND id NOT IN (
                SELECT id FROM history
                WHERE user_id=?
                ORDER BY watched_at DESC
                LIMIT ?
            )
        """, (user_id, user_id, HISTORY_LIMIT))


def get_history(user_id):
    with get_db() as db:
        return db.execute("""
            SELECT m.*, h.watched_at FROM movies m
            JOIN history h ON m.id=h.movie_id
            WHERE h.user_id=? AND m.is_active=1
            ORDER BY h.watched_at DESC LIMIT ?
        """, (user_id, HISTORY_LIMIT)).fetchall()


def clear_history(user_id):
    with get_db() as db:
        db.execute("DELETE FROM history WHERE user_id=?", (user_id,))


# ── Favorites ──────────────────────────────────────────────────────
def add_favorite(user_id, movie_id):
    try:
        with get_db() as db:
            db.execute("INSERT INTO favorites(user_id,movie_id) VALUES(?,?)", (user_id, movie_id))
        return True
    except sqlite3.IntegrityError:
        return False


def remove_favorite(user_id, movie_id):
    with get_db() as db:
        db.execute("DELETE FROM favorites WHERE user_id=? AND movie_id=?", (user_id, movie_id))


def get_favorites(user_id):
    with get_db() as db:
        return db.execute("""
            SELECT m.* FROM movies m
            JOIN favorites f ON m.id=f.movie_id
            WHERE f.user_id=? AND m.is_active=1
            ORDER BY f.saved_at DESC
        """, (user_id,)).fetchall()


def is_favorite(user_id, movie_id):
    with get_db() as db:
        return db.execute(
            "SELECT 1 FROM favorites WHERE user_id=? AND movie_id=?", (user_id, movie_id)
        ).fetchone() is not None


# ── Ratings ────────────────────────────────────────────────────────
def rate_movie(user_id, movie_id, score):
    with get_db() as db:
        db.execute("""
            INSERT INTO ratings(user_id,movie_id,score) VALUES(?,?,?)
            ON CONFLICT(user_id,movie_id) DO UPDATE SET score=excluded.score
        """, (user_id, movie_id, score))
        row = db.execute(
            "SELECT AVG(score) as avg, COUNT(*) as cnt FROM ratings WHERE movie_id=?", (movie_id,)
        ).fetchone()
        db.execute(
            "UPDATE movies SET rating=?, rating_count=? WHERE id=?",
            (round(row["avg"], 1), row["cnt"], movie_id)
        )


def get_user_rating(user_id, movie_id):
    with get_db() as db:
        row = db.execute(
            "SELECT score FROM ratings WHERE user_id=? AND movie_id=?", (user_id, movie_id)
        ).fetchone()
    return row["score"] if row else None


# ═══════════════════════════════════════════════════════════════════
#  KEYBOARDS
# ═══════════════════════════════════════════════════════════════════
def main_menu():
    kb = ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(KeyboardButton("🔍 Qidiruv"), KeyboardButton("📂 Janrlar"),
           KeyboardButton("🏆 Top kinolar"), KeyboardButton("🆕 Yangi kinolar"),
           KeyboardButton("❤️ Saqlanganlar"), KeyboardButton("🕐 Tarix"))
    return kb


def admin_menu():
    kb = ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.add(KeyboardButton("➕ Kino qo'shish"), KeyboardButton("❌ Kino o'chirish"),
           KeyboardButton("📢 Broadcast"), KeyboardButton("📊 Statistika"),
           KeyboardButton("👥 Foydalanuvchilar"), KeyboardButton("🚫 Ban / Unban"),
           KeyboardButton("🎬 Barcha kinolar"), KeyboardButton("🔙 Asosiy menyu"))
    return kb


def cancel_kb():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add(KeyboardButton("❌ Bekor qilish"))
    return kb


def subscribe_kb():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("📢 Kanalga o'tish", url=CHANNEL_LINK))
    kb.add(InlineKeyboardButton("✅ Obuna bo'ldim", callback_data="check_sub"))
    return kb


def genres_kb():
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(*[InlineKeyboardButton(g, callback_data=f"genre:{g}") for g in GENRES])
    return kb


def movie_kb(movie_id, is_fav, user_rating=None):
    kb = InlineKeyboardMarkup(row_width=5)
    stars = [InlineKeyboardButton(
        "⭐" if user_rating and i <= user_rating else "☆",
        callback_data=f"rate:{movie_id}:{i}"
    ) for i in range(1, 6)]
    kb.add(*stars)
    fav_text = "❤️ Saqlangan" if is_fav else "🤍 Saqlash"
    fav_cb = f"fav_remove:{movie_id}" if is_fav else f"fav_add:{movie_id}"
    kb.add(InlineKeyboardButton(fav_text, callback_data=fav_cb),
           InlineKeyboardButton("🔗 Ulashish", callback_data=f"share:{movie_id}"))
    return kb


def movie_list_kb(movies, page, total_pages, prefix, extra=""):
    kb = InlineKeyboardMarkup(row_width=1)
    for m in movies:
        kb.add(InlineKeyboardButton(
            f"🎬 {m['title']} ({m['year'] or '—'}) ⭐{m['rating']}",
            callback_data=f"movie:{m['code']}"
        ))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"{prefix}:{page - 1}:{extra}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("➡️", callback_data=f"{prefix}:{page + 1}:{extra}"))
    if nav:
        kb.add(*nav)
    return kb


def confirm_kb(action, target):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("✅ Ha", callback_data=f"confirm:{action}:{target}"),
           InlineKeyboardButton("❌ Yo'q", callback_data="cancel_action"))
    return kb


def broadcast_confirm_kb():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("✅ Yuborish", callback_data="broadcast_confirm"),
           InlineKeyboardButton("❌ Bekor", callback_data="broadcast_cancel"))
    return kb


# ═══════════════════════════════════════════════════════════════════
#  BOT + FLASK
# ═══════════════════════════════════════════════════════════════════
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode=None, threaded=True)
app = Flask(__name__)

# Thread-safe state management
_state_lock = threading.Lock()
_broadcast_lock = threading.Lock()
_state: dict = {}
_broadcast_msg: dict = {}


def get_state(user_id):
    with _state_lock:
        return _state.get(user_id)


def set_state(user_id, value):
    with _state_lock:
        _state[user_id] = value


def del_state(user_id):
    with _state_lock:
        _state.pop(user_id, None)


def get_broadcast(user_id):
    with _broadcast_lock:
        return _broadcast_msg.get(user_id)


def set_broadcast(user_id, value):
    with _broadcast_lock:
        _broadcast_msg[user_id] = value


def del_broadcast(user_id):
    with _broadcast_lock:
        _broadcast_msg.pop(user_id, None)


# ── Helpers ────────────────────────────────────────────────────────
def is_admin(uid):
    return uid in ADMIN_IDS


def check_subscription(user_id):
    try:
        member = bot.get_chat_member(SUB_CHANNEL, user_id)
        return member.status not in ("left", "kicked")
    except Exception:
        return True


def send_movie(chat_id, code, user_id):
    movie = get_movie_by_code(code)
    if not movie:
        bot.send_message(chat_id, "❌ Kino topilmadi. Kodni tekshiring.")
        return
    increment_views(movie["id"])
    add_history(user_id, movie["id"])
    caption = MOVIE_CAPTION.format(
        title=movie["title"], year=movie["year"] or "—",
        language=movie["language"], genre=movie["genre"],
        rating=movie["rating"], views=movie["views"],
        description=movie["description"], code=movie["code"],
    )
    markup = movie_kb(movie["id"], is_favorite(user_id, movie["id"]), get_user_rating(user_id, movie["id"]))
    try:
        bot.send_video(chat_id, movie["file_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=markup)


def refresh_movie_kb(call, movie_id):
    new_markup = movie_kb(movie_id, is_favorite(call.from_user.id, movie_id),
                          get_user_rating(call.from_user.id, movie_id))
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=new_markup)
    except Exception:
        pass


def inline_list_kb(movies):
    kb = InlineKeyboardMarkup(row_width=1)
    for m in movies:
        kb.add(InlineKeyboardButton(
            f"🎬 {m['title']} ({m['year'] or '—'}) ⭐{m['rating']}",
            callback_data=f"movie:{m['code']}"
        ))
    return kb


# ── /start ────────────────────────────────────────────────────────
@bot.message_handler(commands=["start"])
def cmd_start(msg: Message):
    user = msg.from_user
    upsert_user(user.id, user.username, user.full_name)

    if db_is_banned(user.id):
        bot.send_message(msg.chat.id, "🚫 Siz botdan bloklangansiz.")
        return

    # BIR MARTALIK TEKSHIRUV: Agar foydalanuvchi bazada is_verified=0 bo'lsa, obunani so'raymiz
    if not is_verified(user.id):
        if check_subscription(user.id):
            set_verified(user.id)
            bot.send_message(msg.chat.id, "✅ Obuna tasdiqlandi!", reply_markup=main_menu())
            return
        else:
            bot.send_message(msg.chat.id, NOT_SUBSCRIBED_MSG.format(channel=SUB_CHANNEL),
                             parse_mode="HTML", reply_markup=subscribe_kb())
            return

    # Agar allaqachon verified bo'lsa, start argumentini tekshiramiz (kinoga havola)
    args = msg.text.split()
    if len(args) > 1:
        send_movie(msg.chat.id, args[1].upper(), user.id)
    else:
        bot.send_message(msg.chat.id, WELCOME_MSG, parse_mode="HTML", reply_markup=main_menu())


@bot.message_handler(commands=["admin"])
def cmd_admin(msg: Message):
    if not is_admin(msg.from_user.id):
        return
    bot.send_message(msg.chat.id, "👨‍💼 <b>Admin panel</b>", parse_mode="HTML", reply_markup=admin_menu())


# ── Obuna Callback ─────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data == "check_sub")
def cb_check_sub(call: CallbackQuery):
    if check_subscription(call.from_user.id):
        set_verified(call.from_user.id)
        bot.answer_callback_query(call.id, "✅ Tabriklaymiz!")
        bot.delete_message(call.message.chat.id, call.message.message_id)
        bot.send_message(call.message.chat.id, WELCOME_MSG, parse_mode="HTML", reply_markup=main_menu())
    else:
        bot.answer_callback_query(call.id, "❌ Hali obuna bo'lmadingiz!", show_alert=True)


# ── Qidiruv ───────────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🔍 Qidiruv")
def btn_search(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_search_query"})
    bot.send_message(msg.chat.id, "🔍 Kino nomi yoki kodini yozing:", reply_markup=cancel_kb())


@bot.message_handler(func=lambda m: get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_search_query")
def do_search(msg: Message):
    del_state(msg.from_user.id)
    if msg.text == "❌ Bekor qilish":
        bot.send_message(msg.chat.id, "Bekor qilindi.", reply_markup=main_menu())
        return
    results = search_movies(msg.text.strip())
    if not results:
        bot.send_message(msg.chat.id, "😔 Hech narsa topilmadi.", reply_markup=main_menu())
        return
    if len(results) == 1:
        send_movie(msg.chat.id, results[0]["code"], msg.from_user.id)
    else:
        bot.send_message(msg.chat.id, f"🔍 <b>{len(results)} ta natija:</b>",
                         parse_mode="HTML", reply_markup=inline_list_kb(results))


# ── Janrlar ───────────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "📂 Janrlar")
def btn_genres(msg: Message):
    bot.send_message(msg.chat.id, "📂 <b>Janr tanlang:</b>", parse_mode="HTML", reply_markup=genres_kb())


@bot.callback_query_handler(func=lambda c: c.data.startswith("genre:"))
def cb_genre(call: CallbackQuery):
    genre = call.data.split(":", 1)[1]
    state = get_state(call.from_user.id)

    # Admin kino qo'shish jarayonida janr tanlayotgan bo'lsa
    if is_admin(call.from_user.id) and state and state.get("step") == "wait_genre":
        state["data"]["genre"] = genre
        state["data"]["language"] = "O'zbek"
        state["step"] = "wait_desc"
        set_state(call.from_user.id, state)
        bot.answer_callback_query(call.id, f"✅ {genre}")
        bot.send_message(call.message.chat.id,
                         "📝 <b>6/6 — Kino tavsifini kiriting:</b>\n<i>O'tkazib yuborish: «-» yozing</i>",
                         parse_mode="HTML", reply_markup=cancel_kb())
        return

    # Oddiy foydalanuvchi janr sahifasini ko'rmoqchi
    bot.answer_callback_query(call.id)
    send_genre_page(call.message.chat.id, genre, 0, call.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("genre_page:"))
def cb_genre_page(call: CallbackQuery):
    _, page_str, genre = call.data.split(":", 2)
    send_genre_page(call.message.chat.id, genre, int(page_str), call.message.message_id)
    bot.answer_callback_query(call.id)


def send_genre_page(chat_id, genre, page, msg_id=None):
    total = count_movies_by_genre(genre)
    if total == 0:
        bot.send_message(chat_id, "😔 Bu janrda hozircha kino yo'q.")
        return
    pages = math.ceil(total / ITEMS_PER_PAGE)
    movies = get_movies_by_genre(genre, offset=page * ITEMS_PER_PAGE)
    markup = movie_list_kb(movies, page, pages, "genre_page", genre)
    text = f"📂 <b>{genre}</b> — {total} ta kino"
    if msg_id:
        try:
            bot.edit_message_text(text, chat_id, msg_id, parse_mode="HTML", reply_markup=markup)
        except Exception:
            bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
    else:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


# ── Movie callback ────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("movie:"))
def cb_movie(call: CallbackQuery):
    send_movie(call.message.chat.id, call.data.split(":", 1)[1], call.from_user.id)
    bot.answer_callback_query(call.id)


# ── Top & Yangi ───────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🏆 Top kinolar")
def btn_top(msg: Message):
    movies = get_top_movies(TOP_LIMIT)
    if not movies:
        bot.send_message(msg.chat.id, "😔 Hali reyting yo'q.")
        return
    bot.send_message(msg.chat.id, f"🏆 <b>Top {len(movies)} kino:</b>", parse_mode="HTML",
                     reply_markup=inline_list_kb(movies))


@bot.message_handler(func=lambda m: m.text == "🆕 Yangi kinolar")
def btn_new(msg: Message):
    movies = get_new_movies(10)
    if not movies:
        bot.send_message(msg.chat.id, "😔 Hali kino yo'q.")
        return
    bot.send_message(msg.chat.id, "🆕 <b>Yangi qo'shilgan kinolar:</b>", parse_mode="HTML",
                     reply_markup=inline_list_kb(movies))


# ── Saqlanganlar ──────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "❤️ Saqlanganlar")
def btn_favs(msg: Message):
    movies = get_favorites(msg.from_user.id)
    if not movies:
        bot.send_message(msg.chat.id, "😔 Saqlangan kinolar yo'q.")
        return
    bot.send_message(msg.chat.id, f"❤️ <b>Saqlanganlar ({len(movies)} ta):</b>",
                     parse_mode="HTML", reply_markup=inline_list_kb(movies))


@bot.callback_query_handler(func=lambda c: c.data.startswith("fav_add:"))
def cb_fav_add(call: CallbackQuery):
    movie_id = int(call.data.split(":")[1])
    added = add_favorite(call.from_user.id, movie_id)
    bot.answer_callback_query(call.id, "❤️ Saqlanganlarga qo'shildi!" if added else "Allaqachon saqlangan.")
    refresh_movie_kb(call, movie_id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("fav_remove:"))
def cb_fav_remove(call: CallbackQuery):
    movie_id = int(call.data.split(":")[1])
    remove_favorite(call.from_user.id, movie_id)
    bot.answer_callback_query(call.id, "🗑 O'chirildi.")
    refresh_movie_kb(call, movie_id)


# ── Tarix ─────────────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🕐 Tarix")
def btn_history(msg: Message):
    movies = get_history(msg.from_user.id)
    if not movies:
        bot.send_message(msg.chat.id, "😔 Ko'rish tarixi bo'sh.")
        return
    markup = inline_list_kb(movies)
    markup.add(InlineKeyboardButton("🗑 Tarixni tozalash", callback_data="clear_history"))
    bot.send_message(msg.chat.id, f"🕐 <b>Ko'rish tarixi ({len(movies)} ta):</b>",
                     parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda c: c.data == "clear_history")
def cb_clear_history(call: CallbackQuery):
    clear_history(call.from_user.id)
    bot.answer_callback_query(call.id, "🗑 Tarix tozalandi!")
    bot.delete_message(call.message.chat.id, call.message.message_id)


# ── Reyting ───────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("rate:"))
def cb_rate(call: CallbackQuery):
    _, movie_id_str, score_str = call.data.split(":")
    movie_id = int(movie_id_str)
    score = int(score_str)
    rate_movie(call.from_user.id, movie_id, score)
    bot.answer_callback_query(call.id, f"⭐ {score} baho berdingiz!")
    refresh_movie_kb(call, movie_id)


# ── Ulashish ──────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data.startswith("share:"))
def cb_share(call: CallbackQuery):
    movie_id = int(call.data.split(":")[1])
    movie = get_movie_by_id(movie_id)
    if movie:
        me = bot.get_me()
        link = f"https://t.me/{me.username}?start={movie['code']}"
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("🔗 Do'stga yuborish",
                                    url=f"https://t.me/share/url?url={link}&text=🎬 Bu kinoni ko'ring!"))
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🔗 Ulashish:", reply_markup=kb)


# ── Inline mode ───────────────────────────────────────────────────
@bot.inline_handler(func=lambda q: True)
def inline_query(query: InlineQuery):
    text = query.query.strip()
    if len(text) < 2:
        return
    results = []
    for m in search_movies(text, limit=10):
        results.append(InlineQueryResultArticle(
            id=m["code"],
            title=f"🎬 {m['title']} ({m['year'] or '—'})",
            description=f"⭐{m['rating']} | 👁{m['views']} | {m['genre']}",
            input_message_content=InputTextMessageContent(f"/start {m['code']}")
        ))
    bot.answer_inline_query(query.id, results, cache_time=10)


# ── Noop ──────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: c.data == "noop")
def cb_noop(call: CallbackQuery):
    bot.answer_callback_query(call.id)


# ── Matn (kino kodi) ──────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text and not m.text.startswith("/") and not m.text.startswith("➕")
                                    and not m.text.startswith("❌") and not m.text.startswith("📢")
                                    and not m.text.startswith("📊") and not m.text.startswith("👥")
                                    and not m.text.startswith("🚫") and not m.text.startswith("🎬")
                                    and not m.text.startswith("🔙") and not m.text.startswith("🔍")
                                    and not m.text.startswith("📂") and not m.text.startswith("🏆")
                                    and not m.text.startswith("🆕") and not m.text.startswith("❤️")
                                    and not m.text.startswith("🕐"))
def text_handler(msg: Message):
    if db_is_banned(msg.from_user.id):
        return

    # SO'ROVGA KO'RA: Faqat /start da obuna tekshiriladi. Shuning uchun bu yerda tekshirish olib tashlandi.
    # Foydalanuvchi is_verified bo'lsa, ishlashi kerak.

    movie = get_movie_by_code(msg.text.strip().upper())
    if movie:
        send_movie(msg.chat.id, movie["code"], msg.from_user.id)


# ═══════════════════════════════════════════════════════════════════
#  ADMIN HANDLERS
# ═══════════════════════════════════════════════════════════════════

# ── Asosiy menyu ──────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🔙 Asosiy menyu" and is_admin(m.from_user.id))
def btn_back(msg: Message):
    bot.send_message(msg.chat.id, "Asosiy menyu", reply_markup=main_menu())


# ── Kino qo'shish ─────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "➕ Kino qo'shish" and is_admin(m.from_user.id))
def btn_add_movie(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_video", "data": {}})
    bot.send_message(msg.chat.id,
                     "📹 <b>1/6 — Kino videosini yuboring:</b>\n\nForward yoki to'g'ridan yuklang.",
                     parse_mode="HTML", reply_markup=cancel_kb())


@bot.message_handler(content_types=["video"])
def handle_video(msg: Message):
    if not is_admin(msg.from_user.id):
        return
    state = get_state(msg.from_user.id)
    if not state or state["step"] != "wait_video":
        return
    state["data"]["file_id"] = msg.video.file_id
    state["data"]["message_id"] = msg.forward_from_message_id if msg.forward_from_chat else 0
    state["step"] = "wait_code"
    set_state(msg.from_user.id, state)
    bot.send_message(msg.chat.id, "🔑 <b>2/6 — Kino kodini kiriting:</b>\n\nMasalan: <code>KN001</code>",
                     parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_code")
def step_code(msg: Message):
    if msg.text == "❌ Bekor qilish":
        _admin_cancel(msg)
        return
    code = msg.text.strip().upper()
    if get_movie_by_code(code):
        bot.send_message(msg.chat.id, f"⚠️ <code>{code}</code> allaqachon mavjud.", parse_mode="HTML")
        return
    state = get_state(msg.from_user.id)
    state["data"]["code"] = code
    state["step"] = "wait_title"
    set_state(msg.from_user.id, state)
    bot.send_message(msg.chat.id, "🎬 <b>3/6 — Kino nomini kiriting:</b>", parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_title")
def step_title(msg: Message):
    if msg.text == "❌ Bekor qilish":
        _admin_cancel(msg)
        return
    state = get_state(msg.from_user.id)
    state["data"]["title"] = msg.text.strip()
    state["step"] = "wait_year"
    set_state(msg.from_user.id, state)
    bot.send_message(msg.chat.id, "📅 <b>4/6 — Yili (masalan: 2024):</b>", parse_mode="HTML")


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_year")
def step_year(msg: Message):
    if msg.text == "❌ Bekor qilish":
        _admin_cancel(msg)
        return
    state = get_state(msg.from_user.id)
    state["data"]["year"] = msg.text.strip()
    state["step"] = "wait_genre"
    set_state(msg.from_user.id, state)
    bot.send_message(msg.chat.id, "📂 <b>5/6 — Janrni tanlang:</b>", parse_mode="HTML", reply_markup=genres_kb())


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_desc")
def step_desc(msg: Message):
    if msg.text == "❌ Bekor qilish":
        _admin_cancel(msg)
        return
    state = get_state(msg.from_user.id)
    d = state["data"]
    d["description"] = "" if msg.text.strip() == "-" else msg.text.strip()
    try:
        add_movie(d["code"], d["title"], d.get("year", ""), d.get("language", "O'zbek"),
                  d.get("genre", ""), d.get("description", ""), d["file_id"], d.get("message_id", 0))
        del_state(msg.from_user.id)
        bot.send_message(msg.chat.id,
                         f"✅ <b>Kino qo'shildi!</b>\n\n🎬 {d['title']}\n🔑 Kod: <code>{d['code']}</code>",
                         parse_mode="HTML", reply_markup=admin_menu())
    except Exception as e:
        bot.send_message(msg.chat.id, f"❌ Xato: {e}", reply_markup=admin_menu())


def _admin_cancel(msg):
    del_state(msg.from_user.id)
    bot.send_message(msg.chat.id, "❌ Bekor qilindi.", reply_markup=admin_menu())


# ── Kino o'chirish ────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "❌ Kino o'chirish" and is_admin(m.from_user.id))
def btn_delete_movie(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_delete_code"})
    bot.send_message(msg.chat.id, "🗑 O'chirish uchun kino <b>kodini</b> yozing:", parse_mode="HTML",
                     reply_markup=cancel_kb())


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_delete_code")
def step_delete_code(msg: Message):
    if msg.text == "❌ Bekor qilish":
        del_state(msg.from_user.id)
        bot.send_message(msg.chat.id, "Bekor qilindi.", reply_markup=admin_menu())
        return
    code = msg.text.strip().upper()
    movie = get_movie_by_code(code)
    if not movie:
        bot.send_message(msg.chat.id, f"❌ <code>{code}</code> topilmadi.", parse_mode="HTML",
                         reply_markup=admin_menu())
        del_state(msg.from_user.id)
        return
    del_state(msg.from_user.id)
    bot.send_message(msg.chat.id, f"⚠️ <b>{movie['title']}</b> ({code}) — o'chirilsinmi?",
                     parse_mode="HTML", reply_markup=confirm_kb("delete_movie", code))


@bot.callback_query_handler(func=lambda c: c.data.startswith("confirm:delete_movie:"))
def cb_confirm_delete(call: CallbackQuery):
    code = call.data.split(":")[-1]
    delete_movie(code)
    bot.answer_callback_query(call.id, "✅ O'chirildi!")
    bot.edit_message_text(f"🗑 <code>{code}</code> o'chirildi.", call.message.chat.id, call.message.message_id,
                          parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data == "cancel_action")
def cb_cancel_action(call: CallbackQuery):
    bot.answer_callback_query(call.id, "Bekor qilindi.")
    bot.delete_message(call.message.chat.id, call.message.message_id)


# ── Broadcast ─────────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "📢 Broadcast" and is_admin(m.from_user.id))
def btn_broadcast(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_broadcast_msg"})
    bot.send_message(msg.chat.id, "📢 <b>Yubormoqchi bo'lgan xabaringizni yozing:</b>",
                     parse_mode="HTML", reply_markup=cancel_kb())


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_broadcast_msg")
def step_broadcast_msg(msg: Message):
    if msg.text == "❌ Bekor qilish":
        del_state(msg.from_user.id)
        bot.send_message(msg.chat.id, "Bekor qilindi.", reply_markup=admin_menu())
        return
    set_broadcast(msg.from_user.id, msg)
    del_state(msg.from_user.id)
    count = len(get_all_user_ids())
    bot.send_message(msg.chat.id,
                     f"📋 <b>Ko'rib chiqing:</b>\n\n👥 {count} ta foydalanuvchiga yuboriladi.\n\nTasdiqlaysizmi?",
                     parse_mode="HTML", reply_markup=broadcast_confirm_kb())


@bot.callback_query_handler(func=lambda c: c.data == "broadcast_confirm" and is_admin(c.from_user.id))
def cb_broadcast_send(call: CallbackQuery):
    msg_to_send = get_broadcast(call.from_user.id)
    if not msg_to_send:
        bot.answer_callback_query(call.id, "Xabar topilmadi.")
        return
    bot.answer_callback_query(call.id, "📤 Yuborilmoqda...")
    bot.edit_message_text("📤 Broadcast boshlandi...", call.message.chat.id, call.message.message_id)
    sent = failed = 0
    for uid in get_all_user_ids():
        try:
            bot.copy_message(uid, msg_to_send.chat.id, msg_to_send.message_id)
            sent += 1
            time.sleep(0.03)
        except Exception:
            failed += 1
    del_broadcast(call.from_user.id)
    bot.send_message(call.message.chat.id,
                     f"✅ <b>Broadcast tugadi!</b>\n\n✔️ Yuborildi: {sent}\n❌ Xato: {failed}",
                     parse_mode="HTML", reply_markup=admin_menu())


@bot.callback_query_handler(func=lambda c: c.data == "broadcast_cancel")
def cb_broadcast_cancel(call: CallbackQuery):
    del_broadcast(call.from_user.id)
    bot.answer_callback_query(call.id, "Bekor qilindi.")
    bot.delete_message(call.message.chat.id, call.message.message_id)


# ── Statistika ────────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "📊 Statistika" and is_admin(m.from_user.id))
def btn_stats(msg: Message):
    u = get_user_stats()
    ms = get_movie_stats()
    bot.send_message(msg.chat.id,
                     f"📊 <b>Bot statistikasi</b>\n\n"
                     f"👥 Jami foydalanuvchi: <b>{u['total']}</b>\n"
                     f"📅 Bugun online: <b>{u['today']}</b>\n"
                     f"🚫 Banned: <b>{u['banned']}</b>\n\n"
                     f"🎬 Jami kino: <b>{ms['total']}</b>\n"
                     f"👁 Umumiy ko'rishlar: <b>{ms['views']}</b>",
                     parse_mode="HTML")


# ── Foydalanuvchilar ──────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "👥 Foydalanuvchilar" and is_admin(m.from_user.id))
def btn_users(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_user_query"})
    bot.send_message(msg.chat.id, "👤 Foydalanuvchi ID yoki @username kiriting:", reply_markup=cancel_kb())


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_user_query")
def step_user_query(msg: Message):
    if msg.text == "❌ Bekor qilish":
        del_state(msg.from_user.id)
        bot.send_message(msg.chat.id, "Bekor qilindi.", reply_markup=admin_menu())
        return
    del_state(msg.from_user.id)
    query = msg.text.strip().lstrip("@")
    try:
        user = get_user(int(query))
    except ValueError:
        user = get_user_by_username(query)
    if not user:
        bot.send_message(msg.chat.id, "❌ Topilmadi.", reply_markup=admin_menu())
        return
    status = "🚫 Banned" if user["is_banned"] else "✅ Aktiv"
    bot.send_message(msg.chat.id,
                     f"👤 <b>Foydalanuvchi</b>\n\nID: <code>{user['user_id']}</code>\nIsm: {user['full_name']}\n"
                     f"Username: @{user['username'] or '—'}\nHolat: {status}\nRo'yxatdan: {user['joined_at'][:10]}",
                     parse_mode="HTML",
                     reply_markup=confirm_kb("unban" if user["is_banned"] else "ban", str(user["user_id"])))


# ── Ban / Unban ───────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🚫 Ban / Unban" and is_admin(m.from_user.id))
def btn_ban(msg: Message):
    set_state(msg.from_user.id, {"step": "wait_ban_id"})
    bot.send_message(msg.chat.id, "🚫 Foydalanuvchi <b>ID</b>sini yozing:", parse_mode="HTML",
                     reply_markup=cancel_kb())


@bot.message_handler(func=lambda m: is_admin(m.from_user.id)
                                    and get_state(m.from_user.id) is not None
                                    and get_state(m.from_user.id).get("step") == "wait_ban_id")
def step_ban_id(msg: Message):
    if msg.text == "❌ Bekor qilish":
        del_state(msg.from_user.id)
        bot.send_message(msg.chat.id, "Bekor qilindi.", reply_markup=admin_menu())
        return
    del_state(msg.from_user.id)
    try:
        uid = int(msg.text.strip())
    except ValueError:
        bot.send_message(msg.chat.id, "❌ To'g'ri ID kiriting.", reply_markup=admin_menu())
        return
    user = get_user(uid)
    if not user:
        bot.send_message(msg.chat.id, "❌ Topilmadi.", reply_markup=admin_menu())
        return
    action = "unban" if user["is_banned"] else "ban"
    bot.send_message(msg.chat.id,
                     f"⚠️ <code>{uid}</code> — {'Unban' if user['is_banned'] else 'Ban'} qilinsinmi?",
                     parse_mode="HTML", reply_markup=confirm_kb(action, str(uid)))


@bot.callback_query_handler(func=lambda c: c.data.startswith("confirm:ban:"))
def cb_ban(call: CallbackQuery):
    uid = int(call.data.split(":")[-1])
    ban_user(uid)
    bot.answer_callback_query(call.id, "🚫 Banned!")
    bot.edit_message_text(f"🚫 <code>{uid}</code> banned.", call.message.chat.id, call.message.message_id,
                          parse_mode="HTML")
    try:
        bot.send_message(uid, "🚫 Siz botdan bloklangansiz.")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda c: c.data.startswith("confirm:unban:"))
def cb_unban(call: CallbackQuery):
    uid = int(call.data.split(":")[-1])
    unban_user(uid)
    bot.answer_callback_query(call.id, "✅ Unbanned!")
    bot.edit_message_text(f"✅ <code>{uid}</code> unbanned.", call.message.chat.id, call.message.message_id,
                          parse_mode="HTML")
    try:
        bot.send_message(uid, "✅ Blockdan chiqarildingiz!")
    except Exception:
        pass


# ── Barcha kinolar ────────────────────────────────────────────────
@bot.message_handler(func=lambda m: m.text == "🎬 Barcha kinolar" and is_admin(m.from_user.id))
def btn_all_movies(msg: Message):
    total = count_all_movies()
    pages = max(1, math.ceil(total / ITEMS_PER_PAGE))
    movies = get_all_movies()
    bot.send_message(msg.chat.id, f"🎬 <b>Barcha kinolar</b> — {total} ta",
                     parse_mode="HTML", reply_markup=movie_list_kb(movies, 0, pages, "catalog_page"))


@bot.callback_query_handler(func=lambda c: c.data.startswith("catalog_page:"))
def cb_catalog_page(call: CallbackQuery):
    page = int(call.data.split(":")[1])
    total = count_all_movies()
    pages = max(1, math.ceil(total / ITEMS_PER_PAGE))
    movies = get_all_movies(offset=page * ITEMS_PER_PAGE)
    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id,
                                      reply_markup=movie_list_kb(movies, page, pages, "catalog_page"))
    except Exception:
        pass
    bot.answer_callback_query(call.id)


# ═══════════════════════════════════════════════════════════════════
#  FLASK WEBHOOK
# ═══════════════════════════════════════════════════════════════════
@app.route(f"/{BOT_TOKEN}", methods=["POST"])
def webhook():
    if request.headers.get("content-type") == "application/json":
        update = telebot.types.Update.de_json(request.get_data(as_text=True))
        bot.process_new_updates([update])
        return "OK", 200
    abort(403)


@app.route("/", methods=["GET"])
def index():
    return "🎬 Kino Bot ishlamoqda!", 200


@app.route("/health", methods=["GET"])
def health():
    return {"status": "ok"}, 200


# ═══════════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    init_db()
    log.info("✅ Database tayyor")

    # --- LOKAL TEST UCHUN (O'ZGARISH) ---
    # Webhookni o'chiramiz va Pollingni yoqamiz
    bot.remove_webhook()
    log.info("⚠️ Webhook o'chirildi. Bot polling rejimida ishlamoqda...")
    # ------------------------------------

    # Flask serverini ishga tushirmaymiz (lokal test uchun kerak emas)
    # app.run(host="0.0.0.0", port=PORT, debug=False) <--- Bu qatorni o'chirib qo'ying

    log.info("🚀 Bot ishga tushdi...")

    try:
        # Bot uzluksiz xabarlarni tekshirib turadi
        bot.infinity_polling(timeout=10, long_polling_timeout=5)
    except Exception as e:
        log.error(f"Xatolik yuz berdi: {e}")