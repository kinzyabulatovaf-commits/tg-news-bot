import os
import asyncio
import sqlite3
import time
from datetime import date
from pathlib import Path
import feedparser
from deep_translator import GoogleTranslator
from dateutil import parser as date_parser
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, LinkPreviewOptions
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
import logging
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")
PORT = int(os.getenv("PORT", 8000))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()

DB_PATH = Path(__file__).parent / "news.db"
RSS_FEEDS = [
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
]

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY, lang TEXT DEFAULT 'en')")
        conn.execute("CREATE TABLE IF NOT EXISTS news (id INTEGER PRIMARY KEY, title TEXT, link TEXT UNIQUE, source TEXT, pub_date TEXT, original TEXT, translated TEXT, lang TEXT)")
        conn.commit()

def get_user_lang(chat_id):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT lang FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        return row[0] if row else "en"

def set_user_lang(chat_id, lang):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO users (chat_id, lang) VALUES (?, ?)", (chat_id, lang))
        conn.commit()

def get_or_fetch_news(date_str, lang, offset=0, limit=10):
    logging.info(f"🔍 Запрос новостей: date={date_str}, lang={lang}, offset={offset}, limit={limit}")
    
    # 1. Пробуем взять из БД
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT title, link, source, translated FROM news WHERE pub_date=? AND lang=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (date_str, lang, limit, offset)
        ).fetchall()
        logging.info(f"📦 Найдено в БД: {len(rows)} новостей")
        if rows:
            return rows

    # 2. Если в БД пусто — фетчим из RSS
    logging.info(f"📡 БД пуста, загружаю из RSS...")
    news_data = []
    
    for feed_url in RSS_FEEDS:
        try:
            logging.info(f"🔗 Парсю фид: {feed_url}")
            feed = feedparser.parse(feed_url)
            source = feed.feed.title or "Unknown"
            
            for entry in feed.entries[:5]:  # берём по 5 с каждого, чтобы не долго
                title = entry.get("title", "No title")
                link = entry.get("link", "")
                pub = entry.get("published", "")
                
                # Парсим дату
                try:
                    dt = date_parser.parse(pub)
                    pub_date = dt.strftime("%Y-%m-%d")
                except Exception as e:
                    logging.warning(f"⚠️ Не распарсил дату '{pub}': {e}")
                    pub_date = date.today().isoformat()
                
                logging.info(f"📅 Статья: '{title[:40]}...', дата={pub_date}, нужная={date_str}")
                
                # Фильтруем по дате
                if pub_date != date_str:
                    logging.debug(f"⏭️ Пропускаю: дата не совпадает")
                    continue
                    
                summary = entry.get("summary", "")[:250]

                # Перевод (или нет, если язык совпадает)
                if lang == "en":
                    t_title = title
                    t_sum = summary
                    logging.info(f"✅ EN: беру как есть")
                else:
                    try:
                        tr = GoogleTranslator(source="auto", target=lang)
                        t_title = tr.translate(title)
                        t_sum = tr.translate(summary) if summary else t_title
                        logging.info(f"✅ Переведено на {lang}")
                    except Exception as e:
                        logging.warning(f"⚠️ Ошибка перевода: {e}")
                        t_title, t_sum = title, summary

                # Сохраняем в БД
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO news (title, link, source, pub_date, original, translated, lang) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (title, link, source, pub_date, summary, f"{t_title}|||{t_sum}", lang)
                        )
                    logging.info(f"💾 Сохранено в БД")
                except Exception as e:
                    logging.error(f"❌ Ошибка сохранения: {e}")
                
                news_data.append((t_title, link, source, f"{t_title}|||{t_sum}"))
                time.sleep(0.3)
                
        except Exception as e:
            logging.error(f"❌ Ошибка с фидом {feed_url}: {e}")
    
    logging.info(f"🎯 Итого загружено: {len(news_data)} новостей")
    return news_data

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
    await bot.send_chat_action(msg.chat.id, "typing")
    chat_id = msg.chat.id
    lang = get_user_lang(chat_id)
    today = date.today().isoformat()

    news = get_or_fetch_news(today, lang, offset=0, limit=10)
    await show_news_page(msg, chat_id, lang, today, page=1, news=news)

async def show_news_page(msg_or_cb, chat_id, lang, date_str, page):
    # 🔥 Загружаем ВСЕ новости за дату (для простоты пагинации)
    all_news = get_or_fetch_news(date_str, lang, offset=0, limit=100)
    
    # Режем на страницы по 10
    PAGE_SIZE = 10
    start = (page - 1) * PAGE_SIZE
    end = start + PAGE_SIZE
    page_news = all_news[start:end]
    
    if not page_news:
        text = "📭 На этой странице новостей нет."
        kb = None
    else:
        text = f"📰 Новости на {date_str} ({lang.upper()})\nСтраница {page}/{(len(all_news) + PAGE_SIZE - 1) // PAGE_SIZE}\n\n"
        for i, (title, link, source, translated) in enumerate(page_news, start + 1):
            t_title, t_sum = translated.split("|||") if "|||" in translated else (title, "")
            text += f"{i}. <b>{t_title}</b>\n{t_sum}\n🔗 <a href='{link}'>Источник</a>\n\n"
            if len(text) > 3800:
                break  # лимит Телеграма

        # Кнопки пагинации
        kb = InlineKeyboardBuilder()
        total_pages = (len(all_news) + PAGE_SIZE - 1) // PAGE_SIZE
        if page > 1:
            kb.button(text="⬅️ Назад", callback_data=f"news:{page-1}")
        if page < total_pages:
            kb.button(text="➡️ Вперёд", callback_data=f"news:{page+1}")
        if total_pages > 1:
            kb.adjust(2)

    options = {
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": kb.as_markup() if kb else None,
        "link_preview_options": LinkPreviewOptions(is_disabled=True)
    }
    
    if hasattr(msg_or_cb, "answer"):
        await msg_or_cb.answer(**options)
    else:
        await msg_or_cb.message.edit_text(**options)

@router.callback_query(F.data.startswith("news:"))
async def paginate(cb: CallbackQuery):
    await cb.answer()  # 🔥 Обязательно! Иначе кнопка "зависает"
    page = int(cb.data.split(":")[1])
    chat_id = cb.message.chat.id
    lang = get_user_lang(chat_id)
    today = date.today().isoformat()
    await show_news_page(cb, chat_id, lang, today, page)

async def on_startup(bot: Bot):
    if WEBHOOK_URL:
        await bot.set_webhook(f"{WEBHOOK_URL}/webhook")
        logging.info(f"🌐 Webhook set to {WEBHOOK_URL}/webhook")
    else:
        logging.info("📡 Запуск в polling mode (для локальной разработки)")

async def on_shutdown(bot: Bot):
    if WEBHOOK_URL:
        await bot.delete_webhook()

async def main():
    init_db()
    dp.include_router(router)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    if WEBHOOK_URL:
        # 🔥 Правильная настройка вебхуков для aiogram 3.x + aiohttp
        app = web.Application()
        
        # Создаём обработчик запросов от Telegram
        webhook_handler = SimpleRequestHandler(
            dispatcher=dp,
            bot=bot,
            secret_token=None  # Можно добавить секрет для безопасности
        )
        webhook_handler.register(app, path="/webhook")
        
        # Подключаем приложение к диспетчеру
        setup_application(app, dp, bot=bot)
        
        # Запускаем сервер
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", PORT)
        await site.start()
        
        logging.info(f"✅ Webhook server running on port {PORT}")
        
        # Держим сервер запущенным
        await asyncio.Event().wait()
    else:
        # 📡 Локальный запуск через polling
        logging.info("📡 Running in polling mode (local)")
        await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())