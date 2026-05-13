# main.py — Telegram News Aggregator (v2: Load More + No Date Filter)
import os
import asyncio
import sqlite3
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv

import feedparser
from deep_translator import GoogleTranslator
from aiohttp import web

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, LinkPreviewOptions
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# 🔧 Конфигурация
load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
PORT = int(os.getenv("PORT", 8000))

if not BOT_TOKEN:
    raise ValueError("❌ Переменная BOT_TOKEN не найдена!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()

BASE_DIR = Path(__file__).parent.resolve()
DB_PATH = BASE_DIR / "news.db"

RSS_FEEDS = [
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
    "https://feeds.reuters.com/reuters/technologyNews",
    "https://techcrunch.com/feed/",
    "https://www.theverge.com/rss/index.xml"
]

# 🗄️ База данных
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, lang TEXT DEFAULT 'en')")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS news (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT, link TEXT UNIQUE, source TEXT, pub_date TEXT,
                original TEXT, translated TEXT, lang TEXT
            )
        """)
        conn.commit()
    logging.info("✅ База данных готова")

def get_user_lang(chat_id: int) -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT lang FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        return row[0] if row else "en"

def set_user_lang(chat_id: int, lang: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO users (chat_id, lang) VALUES (?, ?)", (chat_id, lang))
        conn.commit()

# 📰 Загрузка новостей (без фильтра по дате, сортировка по свежести)
def fetch_news(lang: str, offset: int = 0, limit: int = 10) -> tuple[list, bool]:
    logging.info(f"🔍 Запрос: lang={lang}, offset={offset}, limit={limit}")
    
    # 1. Пробуем взять из БД
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT title, link, source, translated FROM news WHERE lang=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (lang, limit, offset)
        ).fetchall()
        if rows:
            has_more = len(rows) == limit
            return [(r["title"], r["link"], r["source"], r["translated"]) for r in rows], has_more

    # 2. Если в БД пусто или мало — грузим из RSS
    logging.info("📡 Загружаю из RSS...")
    all_news = []
    for url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            source = feed.feed.title or "Unknown"
            for entry in feed.entries[:30]:  # Увеличили лимит
                title = entry.get("title", "No title")
                link = entry.get("link", "")
                summary = entry.get("summary", "")[:180]  # Коротко для Telegram
                pub = entry.get("published", datetime.now(timezone.utc).isoformat())

                try:
                    pub_date = datetime.fromisoformat(pub.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
                except:
                    pub_date = "Неизвестно"

                # Перевод
                if lang == "en":
                    t_title, t_sum = title, summary
                else:
                    try:
                        tr = GoogleTranslator(source="auto", target=lang)
                        t_title = tr.translate(title)
                        t_sum = tr.translate(summary) if summary.strip() else t_title
                    except Exception as e:
                        logging.warning(f"⚠️ Перевод: {e}")
                        t_title, t_sum = title, summary

                # Сохраняем
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO news (title, link, source, pub_date, original, translated, lang) VALUES (?,?,?,?,?,?,?)",
                            (title, link, source, pub_date, summary, f"{t_title}|||{t_sum}", lang)
                        )
                except:
                    pass
                    
                all_news.append((t_title, link, source, f"{t_title}|||{t_sum}"))
                time.sleep(0.3)
        except Exception as e:
            logging.error(f"❌ Ошибка фида {url}: {e}")

    # Возвращаем запрошенный срез
    has_more = len(all_news) > limit
    return all_news[offset:offset+limit], has_more

# 🤖 Обработчики
@router.message(Command("start"))
async def cmd_start(msg: Message):
    lang = get_user_lang(msg.chat.id)
    kb = InlineKeyboardBuilder()
    for code, name in [("en", "🇬🇧 English"), ("ru", "🇷🇺 Русский"), ("es", "🇪🇸 Español"), ("de", "🇩🇪 Deutsch")]:
        kb.button(text=name, callback_data=f"lang:{code}")
    kb.adjust(2)
    await msg.answer(f"👋 Привет! Выбери язык новостей:\nТекущий: {lang.upper()}", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("lang:"))
async def set_lang(cb: CallbackQuery):
    lang = cb.data.split(":")[1]
    set_user_lang(cb.message.chat.id, lang)
    await cb.message.edit_text(f"✅ Язык изменён на {lang.upper()}\nОтправь /news для загрузки.")

@router.message(Command("news"))
async def cmd_news(msg: Message):
    try:
        logging.info(f"📩 /news от {msg.chat.id}")
        await bot.send_chat_action(msg.chat.id, "typing")
        lang = get_user_lang(msg.chat.id)
        news_list, has_more = fetch_news(lang, offset=0, limit=10)
        await send_news_message(msg, lang, news_list, has_more)
    except Exception as e:
        logging.error(f"❌ Ошибка в /news: {e}", exc_info=True)
        await msg.answer("⚠️ Ошибка загрузки. Попробуй позже.")

# 📤 Отправка сообщения с новостями
async def send_news_message(target, lang: str, news_list: list, has_more: bool):
    if not news_list:
        await target.answer("📭 Новостей пока нет. Попробуй позже или смени язык.")
        return

    text = f"📰 Последние новости ({lang.upper()})\n\n"
    for i, (title, link, source, translated) in enumerate(news_list, 1):
        t_title, t_sum = translated.split("|||") if "|||" in translated else (title, "")
        text += f"{i}. <b>{t_title}</b>\n{t_sum}\n🔗 <a href='{link}'>Источник</a>\n\n"
        if len(text) > 3800:
            text += "...\n(обрезано из-за лимита Telegram)"
            break

    kb = InlineKeyboardBuilder()
    if has_more:
        # Передаём следующий offset в callback
        next_offset = len(news_list) + (0 if hasattr(target, 'chat') else 0) 
        # Проще: просто храним offset в кнопке. Для первой пачки это 10.
        # Чтобы не усложнять, передадим фиксированный шаг
        kb.button(text="📥 Ещё 10 новостей", callback_data=f"more:10")
    
    options = {
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": kb.as_markup() if has_more else None,
        "link_preview_options": LinkPreviewOptions(is_disabled=True)
    }

    if hasattr(target, "answer"):
        await target.answer(**options)
    else:
        await target.message.reply(**options)

@router.callback_query(F.data.startswith("more:"))
async def load_more(cb: CallbackQuery):
    try:
        await cb.answer()
        offset = int(cb.data.split(":")[1])
        lang = get_user_lang(cb.message.chat.id)
        news_list, has_more = fetch_news(lang, offset=offset, limit=10)
        
        if news_list:
            await send_news_message(cb, lang, news_list, has_more)
        else:
            await cb.message.answer("🏁 Это все свежие новости на данный момент!")
    except Exception as e:
        logging.error(f"❌ Ошибка load_more: {e}")
        await cb.answer("⚠️ Ошибка загрузки", show_alert=True)

# 🌐 Вебхуки / Поллинг
async def on_startup(bot: Bot):
    if WEBHOOK_URL:
        await bot.set_webhook(url=f"{WEBHOOK_URL}/webhook", allowed_updates=dp.resolve_used_update_types())
        logging.info(f"🌐 Webhook: {WEBHOOK_URL}/webhook")
    else:
        await bot.delete_webhook()
        logging.info("📡 Polling mode")

async def on_shutdown(bot: Bot):
    if WEBHOOK_URL: await bot.delete_webhook()

async def main():
    init_db()
    dp.include_router(router)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    if WEBHOOK_URL:
        app = web.Application()
        SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
        setup_application(app, dp, bot=bot)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        logging.info(f"✅ Server on port {PORT}")
        await asyncio.Event().wait()
    else:
        await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())