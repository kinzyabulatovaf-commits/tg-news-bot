# main.py — Telegram News Aggregator (aiogram 3.x)
import os
import asyncio
import sqlite3
import time
import logging
from datetime import datetime, timezone, date
from pathlib import Path
from dotenv import load_dotenv

import feedparser
from deep_translator import GoogleTranslator
from dateutil import parser as date_parser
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
    raise ValueError("❌ Переменная BOT_TOKEN не найдена в .env или настройках Render!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()

BASE_DIR = Path(__file__).parent.resolve()
DB_PATH = BASE_DIR / "news.db"

RSS_FEEDS = [
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
    "https://feeds.reuters.com/reuters/technologyNews",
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

# 📰 Загрузка и перевод новостей
def get_news_for_date(target_date: str, lang: str) -> list:
    logging.info(f"🔍 Запрос: date={target_date}, lang={lang}")
    
    # 1. Пробуем взять из БД
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT title, link, source, translated FROM news WHERE pub_date=? AND lang=? ORDER BY id DESC",
            (target_date, lang)
        ).fetchall()
        if rows:
            logging.info(f"📦 Найдено в БД: {len(rows)} новостей")
            return [(r["title"], r["link"], r["source"], r["translated"]) for r in rows]

    # 2. Грузим из RSS
    logging.info("📡 БД пуста. Загружаю из RSS...")
    news_list = []
    for url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            source = feed.feed.title or "Unknown"
            for entry in feed.entries[:8]:
                title = entry.get("title", "No title")
                link = entry.get("link", "")
                pub = entry.get("published", "")
                
                # Парсим дату (UTC)
                try:
                    dt = date_parser.parse(pub)
                    pub_date = dt.strftime("%Y-%m-%d")
                except Exception:
                    pub_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                
                if pub_date != target_date:
                    continue
                    
                summary = entry.get("summary", "")[:250]
                
                # Перевод (пропускаем, если язык en)
                if lang == "en":
                    t_title, t_sum = title, summary
                else:
                    try:
                        tr = GoogleTranslator(source="auto", target=lang)
                        t_title = tr.translate(title)
                        t_sum = tr.translate(summary) if summary.strip() else t_title
                    except Exception as e:
                        logging.warning(f"⚠️ Ошибка перевода: {e}")
                        t_title, t_sum = title, summary

                # Сохраняем
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO news (title, link, source, pub_date, original, translated, lang) VALUES (?,?,?,?,?,?,?)",
                            (title, link, source, pub_date, summary, f"{t_title}|||{t_sum}", lang)
                        )
                except Exception as e:
                    logging.error(f"❌ Ошибка БД: {e}")
                    
                news_list.append((t_title, link, source, f"{t_title}|||{t_sum}"))
                time.sleep(0.4)  # Защита от блокировки переводчика
        except Exception as e:
            logging.error(f"❌ Ошибка фида {url}: {e}")
            
    logging.info(f"🎯 Загружено из RSS: {len(news_list)} новостей")
    return news_list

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
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        news_list = get_news_for_date(today, lang)
        
        if not news_list:
            await msg.answer(f"📭 На сегодня ({today}) новостей нет.\n💡 Попробуй сменить язык или подожди обновления источников.")
            return
            
        await send_news_page(msg, msg.chat.id, lang, news_list, page=1)
    except Exception as e:
        logging.error(f"❌ Ошибка в /news: {e}", exc_info=True)
        await msg.answer("⚠️ Ошибка загрузки. Попробуй позже или напиши /start.")

# 📄 Пагинация
async def send_news_page(msg_or_cb, chat_id: int, lang: str, all_news: list, page: int):
    PAGE_SIZE = 10
    start = (page - 1) * PAGE_SIZE
    end = start + PAGE_SIZE
    page_news = all_news[start:end]
    total_pages = max(1, (len(all_news) + PAGE_SIZE - 1) // PAGE_SIZE)

    text = f"📰 Новости на {datetime.now(timezone.utc).strftime('%Y-%m-%d')} ({lang.upper()})\nСтр. {page}/{total_pages}\n\n"
    
    for i, (title, link, source, translated) in enumerate(page_news, start + 1):
        t_title, t_sum = translated.split("|||") if "|||" in translated else (title, "")
        text += f"{i}. <b>{t_title}</b>\n{t_sum}\n🔗 <a href='{link}'>Источник</a>\n\n"
        if len(text) > 3800:
            text += "...\n(обрезано из-за лимита Telegram)"
            break

    kb = InlineKeyboardBuilder()
    if page > 1: kb.button(text="⬅️ Назад", callback_data=f"news:{page-1}")
    if page < total_pages: kb.button(text="➡️ Вперёд", callback_data=f"news:{page+1}")
    if total_pages > 1: kb.adjust(2)

    options = {
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": kb.as_markup() if total_pages > 1 else None,
        "link_preview_options": LinkPreviewOptions(is_disabled=True)
    }

    if hasattr(msg_or_cb, "message"):
        await msg_or_cb.message.edit_text(**options)
    else:
        await msg_or_cb.answer(**options)

@router.callback_query(F.data.startswith("news:"))
async def paginate(cb: CallbackQuery):
    try:
        await cb.answer()  # 🔥 Снимает индикатор загрузки
        page = int(cb.data.split(":")[1])
        lang = get_user_lang(cb.message.chat.id)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        news_list = get_news_for_date(today, lang)
        await send_news_page(cb, cb.message.chat.id, lang, news_list, page)
    except Exception as e:
        logging.error(f"❌ Ошибка пагинации: {e}")
        await cb.answer("⚠️ Ошибка переключения", show_alert=True)

# 🌐 Вебхуки / Поллинг
async def on_startup(bot: Bot):
    if WEBHOOK_URL:
        await bot.set_webhook(url=f"{WEBHOOK_URL}/webhook", allowed_updates=dp.resolve_used_update_types())
        logging.info(f"🌐 Webhook установлен: {WEBHOOK_URL}/webhook")
    else:
        await bot.delete_webhook()
        logging.info("📡 Режим Polling (локальная разработка)")

async def on_shutdown(bot: Bot):
    if WEBHOOK_URL:
        await bot.delete_webhook()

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
        logging.info(f"✅ Сервер запущен на порту {PORT}")
        await asyncio.Event().wait()
    else:
        logging.info("🚀 Запуск бота в режиме Polling...")
        await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())