import os
import sqlite3
import logging
from datetime import datetime, timedelta
from urllib.parse import urlparse
from pathlib import Path
from typing import Optional, Dict, Any

from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, ContextTypes, filters
)
from dotenv import load_dotenv

load_dotenv() 

# === Настройка логирования ===
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# === ENV ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0")) if os.getenv("ADMIN_CHAT_ID") else None
TARGET_CHANNEL_ID = os.getenv("TARGET_CHANNEL_ID")
INSTAGRAM_URL = os.getenv("INSTAGRAM_URL", "https://instagram.com/your_account")
STATIC_INVITE_LINK = os.getenv("STATIC_INVITE_LINK")

if not BOT_TOKEN:
    raise SystemExit("❌ Set BOT_TOKEN env var")

# === DB ===
SCRIPT_DIR = Path(__file__).parent.absolute()
DB_PATH = os.path.join(SCRIPT_DIR, os.getenv("DB_PATH", "db.sqlite3"))
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

# Создаем таблицу с улучшенной структурой
cur.executescript("""
CREATE TABLE IF NOT EXISTS applicants (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT,
    username TEXT,
    phone TEXT,
    country_guess TEXT,
    ig TEXT,
    submitted_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    status TEXT DEFAULT 'started',
    notes TEXT,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_applicants_status ON applicants(status);
CREATE INDEX IF NOT EXISTS idx_applicants_submitted ON applicants(submitted_at);
""")
conn.commit()

# === States ===
ASK_CONTACT, WAIT_IG = range(2)

# === Helpers ===
def save_or_update_applicant(user_id, **fields):
    """Сохраняет или обновляет данные applicant'а"""
    try:
        fields['updated_at'] = datetime.now().isoformat()
        keys = ", ".join(fields.keys())
        placeholders = ", ".join("?" for _ in fields)
        updates = ", ".join(f"{k} = excluded.{k}" for k in fields.keys())
        
        query = """
            INSERT INTO applicants (user_id, {})
            VALUES (?, {})
            ON CONFLICT(user_id) DO UPDATE SET {}
        """.format(keys, placeholders, updates)
        
        cur.execute(query, [user_id] + list(fields.values()))
        conn.commit()
        return True
    except sqlite3.Error as e:
        logger.error("Database error in save_or_update_applicant: %s", e)
        return False

def get_applicant(user_id):
    """Получает данные applicant'а по user_id"""
    try:
        cur.execute("""
            SELECT user_id, first_name, username, phone, country_guess, ig, 
                   submitted_at, status, notes 
            FROM applicants WHERE user_id = ?
        """, (user_id,))
        
        row = cur.fetchone()
        if row:
            return dict(row)
        return None
    except sqlite3.Error as e:
        logger.error("Database error in get_applicant: %s", e)
        return None

async def notify_admin(application, data):
    """Отправляет уведомление админу о новой заявке"""
    if not ADMIN_CHAT_ID:
        logger.warning("ADMIN_CHAT_ID not set, skipping admin notification")
        return
    
    text = (
        "✨ <b>Новая заявка в закрытый канал</b>\n\n"
        "👤 <b>Имя:</b> {}\n"
        "🆔 <b>User ID:</b> <code>{}</code>\n"
        "🔗 <b>Username:</b> @{}\n"
        "📱 <b>Телефон:</b> {}\n"
        "🌍 <b>Страна:</b> {}\n"
        "📸 <b>Instagram:</b> {}\n"
        "🕒 <b>Когда:</b> {}\n"
        "📊 <b>Статус:</b> {}"
    ).format(
        data.get('first_name', '—'),
        data['user_id'],
        data.get('username', '—'),
        data.get('phone', '—'),
        data.get('country_guess', '—'),
        data.get('ig', '—'),
        data.get('submitted_at', '—'),
        data.get('status', 'submitted')
    )
    
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data="approve:{}".format(data['user_id'])),
        InlineKeyboardButton("❌ Отклонить", callback_data="reject:{}".format(data['user_id']))
    ]])
    
    try:
        await application.bot.send_message(
            chat_id=ADMIN_CHAT_ID, 
            text=text, 
            parse_mode=ParseMode.HTML, 
            reply_markup=keyboard
        )
        logger.info("Notification sent to admin for user %s", data['user_id'])
    except TelegramError as e:
        logger.error("Failed to notify admin: %s", e)

def guess_country_from_phone(phone):
    """Определяет страну по префиксу телефонного номера"""
    if not phone:
        return None
    
    # Убираем пробелы и плюсы для сравнения
    clean_phone = phone.strip().replace(" ", "").replace("+", "")
    
    country_codes = {
        '7': "🇷🇺 Россия/Казахстан",
        '86': "🇨🇳 Китай",
        '82': "🇰🇷 Корея",
        '90': "🇹🇷 Турция",
        '66': "🇹🇭 Таиланд",
        '44': "🇬🇧 Великобритания",
        '1': "🇺🇸 США/Канада",
        '34': "🇪🇸 Испания",
        '39': "🇮🇹 Италия",
        '33': "🇫🇷 Франция",
        '49': "🇩🇪 Германия",
        '91': "🇮🇳 Индия",
        '81': "🇯🇵 Япония",
        '61': "🇦🇺 Австралия",
        '55': "🇧🇷 Бразилия"
    }
    
    # Проверяем самые распространенные длины кодов
    for code_length in [2, 3, 1]:
        prefix = clean_phone[:code_length]
        if prefix and prefix in country_codes:
            return country_codes[prefix]
    
    return "🌍 Другая страна"

def build_contact_kb():
    """Создает клавиатуру для запроса контакта"""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(text="📲 Поделиться номером", request_contact=True)]],
        resize_keyboard=True, 
        one_time_keyboard=True
    )

def is_valid_instagram(text):
    """Проверяет валидность Instagram username или ссылки"""
    if not text or not isinstance(text, str):
        return False
    
    text = text.strip()
    
    # Проверка username (@username)
    if text.startswith('@'):
        username = text[1:]
        return all(c.isalnum() or c in '._' for c in username) and 1 <= len(username) <= 30
    
    # Проверка ссылки
    if text.startswith(('http://', 'https://')):
        try:
            domain = urlparse(text).netloc.lower()
            return any(ig_domain in domain for ig_domain in [
                'instagram.com', 'instagr.am', 'www.instagram.com'
            ])
        except:
            return False
    
    # Простой username без @
    return all(c.isalnum() or c in '._' for c in text) and 1 <= len(text) <= 30

# === Handlers ===
async def start(update, context):
    """Обработчик команды /start"""
    try:
        user = update.effective_user
        ref = context.args[0] if context.args else None
        
        logger.info("User %s started conversation with ref: %s", user.id, ref)
        
        if not save_or_update_applicant(
            user_id=user.id,
            first_name=user.first_name,
            username=user.username,
            submitted_at=datetime.now().isoformat(),
            status="started",
            notes="ref={}".format(ref) if ref else None
        ):
            await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
            return ConversationHandler.END

        welcome_text = (
            "👋 <b>Добро пожаловать в PetBoo Boutique!</b>\n\n"
            "Чтобы подать заявку в наш закрытый канал, нам нужно:\n"
            "1. 📱 Ваш номер телефона (для проверки страны)\n"
            "2. 📸 Ваш Instagram (для верификации)\n\n"
            "Нажмите кнопку ниже, чтобы поделиться номером телефона:"
        )
        
        await update.message.reply_text(
            welcome_text, 
            parse_mode=ParseMode.HTML,
            reply_markup=build_contact_kb()
        )
        return ASK_CONTACT
        
    except Exception as e:
        logger.error("Error in start handler: %s", e)
        await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
        return ConversationHandler.END

async def got_contact(update, context):
    """Обработчик получения контакта"""
    try:
        if not update.message or not update.message.contact:
            await update.message.reply_text(
                "Пожалуйста, используйте кнопку «Поделиться номером».",
                reply_markup=build_contact_kb()
            )
            return ASK_CONTACT

        contact = update.message.contact
        user = update.effective_user
        
        # Проверяем, что контакт принадлежит пользователю
        if contact.user_id and contact.user_id != user.id:
            await update.message.reply_text(
                "Пожалуйста, поделитесь своим номером телефона.",
                reply_markup=build_contact_kb()
            )
            return ASK_CONTACT

        phone = contact.phone_number
        country = guess_country_from_phone(phone)
        
        logger.info("User %s shared phone: %s, country: %s", user.id, phone, country)

        if not save_or_update_applicant(
            user_id=user.id,
            phone=phone,
            country_guess=country,
            status="phone_collected"
        ):
            await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
            return ConversationHandler.END

        ig_instructions = (
            "✅ <b>Отлично! Номер получен.</b>\n\n"
            "📸 <b>Шаг 2: Проверка Instagram</b>\n\n"
            "1. Подпишитесь на наш Instagram: {}\n"
            "2. Напишите нам в Direct сообщение о желании вступить в чат\n"
            "3. Укажите ваш город и страну\n\n"
            "🔍 <b>Для завершения заявки пришлите сюда:</b>\n"
            "• Ваш @username в Instagram\n"
            "• Или ссылку на ваш профиль"
        ).format(INSTAGRAM_URL)
        
        await update.message.reply_text(
            ig_instructions,
            parse_mode=ParseMode.HTML,
            reply_markup=ReplyKeyboardRemove()
        )
        return WAIT_IG
        
    except Exception as e:
        logger.error("Error in got_contact handler: %s", e)
        await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
        return ConversationHandler.END

async def got_ig(update, context):
    """Обработчик получения Instagram данных"""
    try:
        user = update.effective_user
        ig_text = update.message.text.strip()
        
        logger.info("User %s submitted IG: %s", user.id, ig_text)
        
        if not ig_text:
            await update.message.reply_text("Пожалуйста, пришлите ваш Instagram @username или ссылку.")
            return WAIT_IG
        
        if not is_valid_instagram(ig_text):
            await update.message.reply_text(
                "❌ <b>Неверный формат Instagram</b>\n\n"
                "Пожалуйста, пришлите в одном из форматов:\n"
                "• @username\n"
                "• instagram.com/username\n"
                "• https://instagram.com/username",
                parse_mode=ParseMode.HTML
            )
            return WAIT_IG

        # Нормализуем Instagram (убираем @ и http)
        ig_normalized = ig_text.replace('@', '').replace('https://', '').replace('http://', '')
        
        if not save_or_update_applicant(
            user_id=user.id,
            ig=ig_normalized,
            status="submitted",
            submitted_at=datetime.now().isoformat()
        ):
            await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
            return ConversationHandler.END

        # Получаем полные данные для уведомления
        applicant_data = get_applicant(user.id) or {"user_id": user.id}
        await notify_admin(context.application, applicant_data)

        success_text = (
            "🎉 <b>Заявка отправлена на модерацию!</b>\n\n"
            "✅ <b>Что дальше?</b>\n"
            "• Мы проверим вашу подписку в Instagram\n"
            "• Обычно это занимает несколько часов\n"
            "• Вы получите уведомление о решении\n\n"
            "<i>Спасибо за ваше терпение!</i>"
        )
        
        await update.message.reply_text(success_text, parse_mode=ParseMode.HTML)
        return ConversationHandler.END
        
    except Exception as e:
        logger.error("Error in got_ig handler: %s", e)
        await update.message.reply_text("❌ Произошла ошибка. Попробуйте позже.")
        return ConversationHandler.END

async def handle_admin_decision(update, context):
    """Обработчик решений админа (approve/reject)"""
    query = update.callback_query
    await query.answer()
    
    try:
        action, user_id_str = query.data.split(':')
        user_id = int(user_id_str)
        
        new_status = "approved" if action == "approve" else "rejected"
        status_emoji = "✅" if action == "approve" else "❌"
        
        logger.info("Admin %s %s user %s", query.from_user.id, action, user_id)
        
        if not save_or_update_applicant(user_id, status=new_status):
            await query.edit_message_text("❌ Ошибка при обновлении статуса")
            return

        # Обновляем сообщение у админа
        status_text = "ОДОБРЕНА ✅" if action == "approve" else "ОТКЛОНЕНА ❌"
        await query.edit_message_text(
            text="{}\n\n{} <b>Статус: {}</b>".format(query.message.text, status_emoji, status_text),
            parse_mode=ParseMode.HTML
        )

        # Обработка одобренной заявки
        if action == "approve":
            try:
                if STATIC_INVITE_LINK:
                    invite_link = STATIC_INVITE_LINK
                elif TARGET_CHANNEL_ID:
                    chat = await context.bot.get_chat(TARGET_CHANNEL_ID)
                    invite_link_obj = await chat.create_invite_link(
                        name="Invite_{}".format(user_id),
                        creates_join_request=True,
                        expire_date=datetime.now() + timedelta(hours=24),
                        member_limit=1
                    )
                    invite_link = invite_link_obj.invite_link
                else:
                    raise ValueError("TARGET_CHANNEL_ID not set")
                
                success_message = (
                    "🎉 <b>Ваша заявка одобрена!</b>\n\n"
                    "Добро пожаловать в закрытый чат PetBoo Boutique!\n\n"
                    "👉 {}\n\n"
                    "<i>Ссылка действительна 24 часа</i>"
                ).format(invite_link)
                
                await context.bot.send_message(
                    chat_id=user_id,
                    text=success_message,
                    parse_mode=ParseMode.HTML
                )
                
                logger.info("Invite sent to user %s", user_id)
                
            except Exception as e:
                error_msg = "Не удалось отправить приглашение пользователю {}: {}".format(user_id, e)
                logger.error(error_msg)
                if ADMIN_CHAT_ID:
                    await context.bot.send_message(
                        chat_id=ADMIN_CHAT_ID,
                        text="❌ {}".format(error_msg)
                    )

        # Обработка отклоненной заявки
        elif action == "reject":
            try:
                reject_message = (
                    "❌ <b>Заявка отклонена</b>\n\n"
                    "К сожалению, ваша заявка на вступление "
                    "в закрытый чат PetBoo Boutique не была одобрена.\n\n"
                    "<i>По вопросам обращайтесь к администратору</i>"
                )
                
                await context.bot.send_message(
                    chat_id=user_id,
                    text=reject_message,
                    parse_mode=ParseMode.HTML
                )
                
            except Exception as e:
                error_msg = "Не удалось уведомить пользователя {} об отказе: {}".format(user_id, e)
                logger.error(error_msg)
                
    except Exception as e:
        logger.error("Error in handle_admin_decision: %s", e)
        await query.edit_message_text("❌ Ошибка при обработке запроса")

async def cancel(update, context):
    """Обработчик отмены диалога"""
    await update.message.reply_text(
        "Диалог прерван. Если захотите подать заявку снова, напишите /start",
        reply_markup=ReplyKeyboardRemove()
    )
    return ConversationHandler.END

async def stats_command(update, context):
    """Команда статистики для админа"""
    if not ADMIN_CHAT_ID or update.effective_user.id != ADMIN_CHAT_ID:
        await update.message.reply_text("❌ Эта команда только для администратора")
        return
    
    try:
        # Статистика по статусам
        cur.execute("""
            SELECT status, COUNT(*) as count 
            FROM applicants 
            GROUP BY status 
            ORDER BY count DESC
        """)
        stats = cur.fetchall()
        
        # Заявки за сегодня
        cur.execute("""
            SELECT COUNT(*) 
            FROM applicants 
            WHERE DATE(submitted_at) = DATE('now')
        """)
        today_count = cur.fetchone()[0]
        
        # Всего заявок
        cur.execute("SELECT COUNT(*) FROM applicants")
        total_count = cur.fetchone()[0]
        
        text = "📊 <b>Статистика заявок</b>\n\n"
        
        for row in stats:
            status, count = row['status'], row['count']
            emoji = "✅" if status == "approved" else "❌" if status == "rejected" else "⏳"
            text += "{} {}: {}\n".format(emoji, status, count)
        
        text += "\n📈 <b>Сегодня:</b> {}\n".format(today_count)
        text += "📋 <b>Всего:</b> {}".format(total_count)
        
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)
        
    except sqlite3.Error as e:
        logger.error("Database error in stats: %s", e)
        await update.message.reply_text("❌ Ошибка при получении статистики")

async def getid_command(update, context):
    """Команда для получения ID чата"""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    
    response = (
        "👤 <b>Ваши ID:</b>\n"
        "• User ID: <code>{}</code>\n"
        "• Chat ID: <code>{}</code>\n\n"
        "<i>Сообщите эти данные администратору при необходимости</i>"
    ).format(user_id, chat_id)
    
    await update.message.reply_text(response, parse_mode=ParseMode.HTML)

async def error_handler(update, context):
    """Глобальный обработчик ошибок"""
    logger.error("Exception while handling update:", exc_info=context.error)
    
    if isinstance(update, Update) and update.effective_user:
        try:
            await context.bot.send_message(
                chat_id=update.effective_user.id,
                text="❌ Произошла непредвиденная ошибка. Попробуйте позже."
            )
        except:
            pass

def main():
    """Основная функция запуска бота"""
    try:
        application = Application.builder().token(BOT_TOKEN).build()
        
        # Обработчик диалога подачи заявки
        conv_handler = ConversationHandler(
            entry_points=[CommandHandler('start', start)],
            states={
                ASK_CONTACT: [MessageHandler(filters.CONTACT, got_contact)],
                WAIT_IG: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_ig)],
            },
            fallbacks=[CommandHandler('cancel', cancel)],
            allow_reentry=True
        )

        # Регистрируем обработчики
        application.add_handler(conv_handler)
        application.add_handler(CallbackQueryHandler(handle_admin_decision, pattern=r"^(approve|reject):\d+$"))
        application.add_handler(CommandHandler('stats', stats_command))
        application.add_handler(CommandHandler('getid', getid_command))
        
        # Обработчик ошибок
        application.add_error_handler(error_handler)

        logger.info("🤖 Бот запущен и готов к работе!")
        print("✅ Бот успешно запущен! Нажмите Ctrl+C для остановки.")
        
        application.run_polling(
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES
        )
        
    except Exception as e:
        logger.critical("Failed to start bot: %s", e)
        raise

if __name__ == '__main__':
    main()