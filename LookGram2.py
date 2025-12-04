import asyncio
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram import types
import logging
import aiosqlite
import random
from datetime import datetime, timedelta
from collections import defaultdict
from pathlib import Path
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, 
    BusinessMessagesDeleted,
    BusinessConnection,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    LabeledPrice,
    PreCheckoutQuery,
)
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

# ============ НАСТРОЙКИ ============
BOT_TOKEN = "8204470164:AAFE3IQHrouB4edoKn0QAt7Mo6vxlllffus"  # Токен бота от @BotFather

# Список ID администраторов (могут выдавать подписки)
ADMIN_IDS = [5962220451]

# Настройки подписки
TRIAL_DAYS = 3  # Количество пробных дней
SUBSCRIPTION_DAYS = 30  # Дней за одну оплату
STARS_PRICE = 1  # Цена в звёздах Telegram
REFERRAL_BONUS_DAYS = 2  # Дней за каждого реферала

# Контакт для покупки
SUPPORT_USERNAME = "@ere_smin"

# Путь к базе данных
DB_PATH = Path(__file__).parent / "bot_database.db"

# Максимальное количество сообщений в кэше на чат
MAX_CACHE_PER_CHAT = 500

# За сколько дней до окончания уведомлять
NOTIFY_DAYS_BEFORE = [3, 1, 0]  # За 3 дня, за 1 день, в день окончания
# ===================================

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Инициализация бота
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
scheduler = AsyncIOScheduler()

# Кэш сообщений
message_cache: dict[str, dict[int, dict[int, dict]]] = defaultdict(lambda: defaultdict(dict))

# Активные бизнес-подключения
business_connections: dict[str, int] = {}

# Кэш отправленных уведомлений (чтобы не спамить)
sent_notifications: set[str] = set()

# Кэш капчи для новых пользователей: {user_id: {"answer": int, "referrer_id": int | None}}
captcha_pending: dict[int, dict] = {}


def is_admin(user_id: int) -> bool:
    """Проверка является ли пользователь админом."""
    return user_id in ADMIN_IDS


# ============ БАЗА ДАННЫХ ============

async def init_db() -> None:
    """Инициализация базы данных."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                trial_used INTEGER DEFAULT 0,
                subscription_until TIMESTAMP,
                is_blocked INTEGER DEFAULT 0,
                last_notified TEXT,
                referrer_id INTEGER,
                referral_count INTEGER DEFAULT 0
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount INTEGER,
                payment_type TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                message_text TEXT,
                sent_count INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER,
                referred_id INTEGER,
                bonus_given INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (referrer_id) REFERENCES users(user_id),
                FOREIGN KEY (referred_id) REFERENCES users(user_id)
            )
        """)
        
        # Добавляем колонки если их нет (для существующей БД)
        try:
            await db.execute("ALTER TABLE users ADD COLUMN referrer_id INTEGER")
        except:
            pass
        try:
            await db.execute("ALTER TABLE users ADD COLUMN referral_count INTEGER DEFAULT 0")
        except:
            pass
        
        await db.commit()


async def get_user(user_id: int) -> dict | None:
    """Получить информацию о пользователе."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def get_all_users() -> list[dict]:
    """Получить всех пользователей."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE is_blocked = 0") as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]


async def get_expiring_users(days: int) -> list[dict]:
    """Получить пользователей с истекающей подпиской."""
    target_date = datetime.now() + timedelta(days=days)
    start = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    end = target_date.replace(hour=23, minute=59, second=59, microsecond=999999)
    
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM users 
               WHERE is_blocked = 0 
               AND subscription_until BETWEEN ? AND ?""",
            (start, end)
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]


async def create_user(user_id: int, username: str, first_name: str, referrer_id: int = None) -> None:
    """Создать нового пользователя с пробным периодом."""
    trial_until = datetime.now() + timedelta(days=TRIAL_DAYS)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT OR IGNORE INTO users 
               (user_id, username, first_name, trial_used, subscription_until, referrer_id) 
               VALUES (?, ?, ?, 1, ?, ?)""",
            (user_id, username, first_name, trial_until, referrer_id)
        )
        await db.commit()


async def add_referral(referrer_id: int, referred_id: int, has_premium: bool) -> bool:
    """Добавить реферала и начислить бонус если есть Premium."""
    async with aiosqlite.connect(DB_PATH) as db:
        # Проверяем, не был ли уже этот реферал записан
        async with db.execute(
            "SELECT id FROM referrals WHERE referred_id = ?", (referred_id,)
        ) as cursor:
            if await cursor.fetchone():
                return False
        
        # Записываем реферала
        await db.execute(
            "INSERT INTO referrals (referrer_id, referred_id, bonus_given) VALUES (?, ?, ?)",
            (referrer_id, referred_id, 1 if has_premium else 0)
        )
        
        # Увеличиваем счётчик рефералов
        await db.execute(
            "UPDATE users SET referral_count = referral_count + 1 WHERE user_id = ?",
            (referrer_id,)
        )
        await db.commit()
    
    # Начисляем бонус только если у реферала Premium
    if has_premium:
        await extend_subscription(referrer_id, REFERRAL_BONUS_DAYS)
        return True
    return False


async def get_referral_stats(user_id: int) -> dict:
    """Получить статистику рефералов пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        # Всего рефералов
        async with db.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (user_id,)
        ) as cursor:
            total = (await cursor.fetchone())[0]
        
        # С бонусом (Premium)
        async with db.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id = ? AND bonus_given = 1", (user_id,)
        ) as cursor:
            with_bonus = (await cursor.fetchone())[0]
    
    return {
        "total": total,
        "with_bonus": with_bonus,
        "bonus_days": with_bonus * REFERRAL_BONUS_DAYS
    }


async def update_user_notification(user_id: int, notif_key: str) -> None:
    """Обновить статус уведомления пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET last_notified = ? WHERE user_id = ?",
            (notif_key, user_id)
        )
        await db.commit()


async def block_user(user_id: int) -> None:
    """Заблокировать пользователя (не отправлять сообщения)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET is_blocked = 1 WHERE user_id = ?", (user_id,)
        )
        await db.commit()


async def unblock_user(user_id: int) -> None:
    """Разблокировать пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET is_blocked = 0 WHERE user_id = ?", (user_id,)
        )
        await db.commit()


async def extend_subscription(user_id: int, days: int) -> datetime:
    """Продлить подписку пользователя."""
    user = await get_user(user_id)
    
    if user and user["subscription_until"]:
        current_until = datetime.fromisoformat(user["subscription_until"])
        if current_until > datetime.now():
            new_until = current_until + timedelta(days=days)
        else:
            new_until = datetime.now() + timedelta(days=days)
    else:
        new_until = datetime.now() + timedelta(days=days)
    
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET subscription_until = ?, last_notified = NULL WHERE user_id = ?",
            (new_until, user_id)
        )
        await db.commit()
    
    return new_until


async def remove_subscription(user_id: int) -> bool:
    """Убрать подписку у пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET subscription_until = NULL WHERE user_id = ?",
            (user_id,)
        )
        await db.commit()
    return True


async def add_payment(user_id: int, amount: int, payment_type: str) -> None:
    """Записать платёж."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO payments (user_id, amount, payment_type) VALUES (?, ?, ?)",
            (user_id, amount, payment_type)
        )
        await db.commit()


async def check_subscription(user_id: int) -> tuple[bool, str]:
    """Проверить активна ли подписка."""
    if is_admin(user_id):
        return True, "👑 Администратор"
    
    user = await get_user(user_id)
    
    if not user:
        return False, "Не зарегистрирован"
    
    if not user["subscription_until"]:
        return False, "Нет подписки"
    
    until = datetime.fromisoformat(user["subscription_until"])
    
    if until > datetime.now():
        days_left = (until - datetime.now()).days
        hours_left = ((until - datetime.now()).seconds // 3600)
        if days_left > 0:
            return True, f"✅ Активна до {until.strftime('%d.%m.%Y')} ({days_left} дн.)"
        else:
            return True, f"✅ Активна ещё {hours_left} ч."
    
    return False, "❌ Подписка истекла"


async def get_stats() -> dict:
    """Получить статистику бота."""
    async with aiosqlite.connect(DB_PATH) as db:
        # Всего пользователей
        async with db.execute("SELECT COUNT(*) FROM users") as cursor:
            total_users = (await cursor.fetchone())[0]
        
        # Активные подписки
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE subscription_until > ?",
            (datetime.now(),)
        ) as cursor:
            active_subs = (await cursor.fetchone())[0]
        
        # Платежей за всё время
        async with db.execute("SELECT COUNT(*), SUM(amount) FROM payments") as cursor:
            row = await cursor.fetchone()
            total_payments = row[0] or 0
            total_amount = row[1] or 0
        
        # Платежей за сегодня
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        async with db.execute(
            "SELECT COUNT(*), SUM(amount) FROM payments WHERE created_at >= ?",
            (today,)
        ) as cursor:
            row = await cursor.fetchone()
            today_payments = row[0] or 0
            today_amount = row[1] or 0
    
    return {
        "total_users": total_users,
        "active_subs": active_subs,
        "total_payments": total_payments,
        "total_amount": total_amount,
        "today_payments": today_payments,
        "today_amount": today_amount,
    }


# ============ КЛАВИАТУРЫ ============

def get_start_keyboard(is_subscribed: bool) -> InlineKeyboardMarkup:
    """Главная клавиатура при /start."""
    buttons = []
    
    if is_subscribed:
        # Для тех у кого есть подписка - кнопка продления
        buttons.append([
            InlineKeyboardButton(
                text=f"⭐ Оплатить подписку (+{SUBSCRIPTION_DAYS} дней)", 
                callback_data="buy_loop"
            )
        ])
    else:
        # Для новых - кнопка покупки
        buttons.append([
            InlineKeyboardButton(
                text=f"⭐ Оплатить {STARS_PRICE} звёзд", 
                callback_data="buy_loop"
            )
        ])
    




    # Добавляем кнопки
    buttons.append([
        InlineKeyboardButton(text="💳 Инструкция по подключению", callback_data="help")
    ])
    buttons.append([
        InlineKeyboardButton(text="👥 Рефералы", callback_data="referrals"),
        InlineKeyboardButton(text="📖 О боте", callback_data="about")
    ])

    # Возвращаем клавиатуру
    return InlineKeyboardMarkup(inline_keyboard=buttons)



def get_subscription_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура покупки подписки."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"⭐ Оплатить {STARS_PRICE} звёзд (Telegram)",
            callback_data="pay_stars"
        )],
        [InlineKeyboardButton(
            text=f"💬 Написать {SUPPORT_USERNAME}",
            callback_data="contact_seller"
        )],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")],
    ])


def get_payment_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура после отправки счёта."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"💬 Помощь: {SUPPORT_USERNAME}",
            url=f"https://t.me/{SUPPORT_USERNAME.replace('@', '')}"
        )],
    ])


def get_back_keyboard() -> InlineKeyboardMarkup:
    """Кнопка назад."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ В главное меню", callback_data="back_to_main")],
    ])


def get_admin_keyboard() -> InlineKeyboardMarkup:
    """Админ-панель."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats"),
            InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_users"),
        ],
        [
            InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast"),
            InlineKeyboardButton(text="🔔 Уведомления", callback_data="admin_notify"),
        ],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")],
    ])


def get_admin_user_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Действия с пользователем."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="➕ Выдать 30 дней", 
                callback_data=f"give_{user_id}_30"
            ),
            InlineKeyboardButton(
                text="➕ 7 дней", 
                callback_data=f"give_{user_id}_7"
            ),
        ],
        [
            InlineKeyboardButton(
                text="❌ Убрать подписку", 
                callback_data=f"remove_sub_{user_id}"
            ),
        ],
        [
            InlineKeyboardButton(
                text="🚫 Заблокировать", 
                callback_data=f"block_{user_id}"
            ),
            InlineKeyboardButton(
                text="✅ Разблокировать", 
                callback_data=f"unblock_{user_id}"
            ),
        ],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="admin_users")],
    ])


def get_expired_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура для уведомления об истечении."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"⭐ Оплатить {STARS_PRICE} звёзд",
            callback_data="pay_stars"
        )],
        [InlineKeyboardButton(
            text=f"💬 {SUPPORT_USERNAME}",
            url=f"https://t.me/{SUPPORT_USERNAME.replace('@', '')}"
        )],
    ])


# ============ ПЛАНИРОВЩИК УВЕДОМЛЕНИЙ ============

async def check_expiring_subscriptions() -> None:
    """Проверка и отправка уведомлений об истекающих подписках."""
    logger.info("Проверка истекающих подписок...")
    
    for days in NOTIFY_DAYS_BEFORE:
        users = await get_expiring_users(days)
        
        for user in users:
            user_id = user["user_id"]
            notif_key = f"{days}d_{datetime.now().strftime('%Y-%m-%d')}"
            
            # Проверяем, отправляли ли уже уведомление
            if user.get("last_notified") == notif_key:
                continue
            
            if days == 0:
                text = (
                    f"⚠️ <b>Подписка истекает сегодня!</b>\n\n"
                    f"Ваша подписка заканчивается сегодня.\n"
                    f"Продлите её, чтобы продолжить пользоваться ботом."
                )
            elif days == 1:
                text = (
                    f"⏰ <b>Подписка истекает завтра!</b>\n\n"
                    f"Осталось меньше суток до окончания подписки.\n"
                    f"Не забудьте продлить!"
                )
            else:
                text = (
                    f"📅 <b>Напоминание о подписке</b>\n\n"
                    f"Ваша подписка истекает через <b>{days} дня</b>.\n"
                    f"Продлите заранее, чтобы не потерять доступ!"
                )
            
            try:
                await bot.send_message(
                    user_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_expired_keyboard()
                )
                await update_user_notification(user_id, notif_key)
                logger.info(f"Уведомление отправлено: {user_id} ({days} дней)")
            except Exception as e:
                logger.error(f"Ошибка отправки уведомления {user_id}: {e}")
                if "blocked" in str(e).lower():
                    await block_user(user_id)


async def send_broadcast(admin_id: int, text: str) -> tuple[int, int]:
    """Отправить рассылку всем пользователям."""
    users = await get_all_users()
    sent = 0
    failed = 0
    
    for user in users:
        try:
            await bot.send_message(
                user["user_id"],
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=get_back_keyboard()
            )
            sent += 1
            await asyncio.sleep(0.05)  # Небольшая задержка
        except Exception as e:
            failed += 1
            if "blocked" in str(e).lower():
                await block_user(user["user_id"])
    
    # Сохраняем в историю
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO broadcasts (admin_id, message_text, sent_count) VALUES (?, ?, ?)",
            (admin_id, text, sent)
        )
        await db.commit()
    
    return sent, failed


# ============ ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ============

def get_media_info(message: Message) -> str:
    """Получить информацию о медиа."""
    if message.photo:
        return "📷 Фото"
    elif message.video:
        return "🎬 Видео"
    elif message.audio:
        return "🎵 Аудио"
    elif message.voice:
        return "🎤 Голосовое"
    elif message.video_note:
        return "📹 Видеосообщение"
    elif message.document:
        return f"📄 {message.document.file_name or 'Документ'}"
    elif message.sticker:
        return f"🎭 Стикер {message.sticker.emoji or ''}"
    elif message.animation:
        return "🎞 GIF"
    elif message.poll:
        return f"📊 {message.poll.question}"
    elif message.contact:
        return f"👤 {message.contact.first_name}"
    elif message.location:
        return "📍 Локация"
    return ""


def format_user_info(message: Message) -> str:
    """Форматирует информацию об отправителе."""
    user = message.from_user
    if not user:
        return "Неизвестный"
    name = user.first_name or ""
    if user.last_name:
        name += f" {user.last_name}"
    username = f" (@{user.username})" if user.username else ""
    return f"{name}{username}"


def cache_message(business_connection_id: str, message: Message) -> None:
    """Сохраняет сообщение в кэш."""
    chat_id = message.chat.id
    msg_id = message.message_id
    cache = message_cache[business_connection_id][chat_id]
    
    if len(cache) >= MAX_CACHE_PER_CHAT:
        oldest_id = min(cache.keys())
        del cache[oldest_id]
    
    # Извлекаем file_id для медиа (чтобы потом отправить напрямую, а не через copy_to)
    media_type = None
    file_id = None
    
    if message.photo:
        media_type = "photo"
        file_id = message.photo[-1].file_id  # Берём наибольшее разрешение
    elif message.video:
        media_type = "video"
        file_id = message.video.file_id
    elif message.audio:
        media_type = "audio"
        file_id = message.audio.file_id
    elif message.voice:
        media_type = "voice"
        file_id = message.voice.file_id
    elif message.video_note:
        media_type = "video_note"
        file_id = message.video_note.file_id
    elif message.document:
        media_type = "document"
        file_id = message.document.file_id
    elif message.sticker:
        media_type = "sticker"
        file_id = message.sticker.file_id
    elif message.animation:
        media_type = "animation"
        file_id = message.animation.file_id
    
    cache[msg_id] = {
        "text": message.text or message.caption or "",
        "sender": format_user_info(message),
        "sender_id": message.from_user.id if message.from_user else 0,
        "chat_id": chat_id,
        "chat_name": message.chat.first_name or message.chat.title or "Чат",
        "date": message.date,
        "media_info": get_media_info(message),
        "has_media": bool(media_type),
        "media_type": media_type,
        "file_id": file_id,
    }


async def send_deleted_notification(owner_id: int, cached_data: dict) -> None:
    """Отправляет уведомление об удалённом сообщении."""
    is_active, _ = await check_subscription(owner_id)
    if not is_active:
        return
    
    header = (
        f"🗑 <b>УДАЛЁННОЕ СООБЩЕНИЕ</b>\n"
        f"━━━━━━━━━━━\n"
        f"👤 <b>От:</b> {cached_data['sender']}\n"
    )
    
    if cached_data["media_info"]:
        header += f"📎 <b>Медиа:</b> {cached_data['media_info']}\n"
    
    # Проверяем, есть ли текст в сообщении
    text_content = cached_data.get("text", "")
    
    # Если есть текст или медиа, добавляем разделитель
    if text_content or cached_data["has_media"]:
        header += "━━━━━━━━━━━\n"
    
    text_content = cached_data["text"]
    if text_content:
        text_content = (text_content
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
        header += f"<blockquote>{text_content}</blockquote>"
    
    try:
        await bot.send_message(owner_id, header, parse_mode=ParseMode.HTML)
        
        # Отправляем медиа напрямую через file_id (вместо copy_to, т.к. сообщение удалено)
        if cached_data["has_media"] and cached_data.get("file_id"):
            media_type = cached_data.get("media_type")
            file_id = cached_data["file_id"]
            caption = cached_data["text"] if cached_data["text"] else None
            
            try:
                if media_type == "photo":
                    await bot.send_photo(owner_id, file_id, caption=caption)
                elif media_type == "video":
                    await bot.send_video(owner_id, file_id, caption=caption)
                elif media_type == "audio":
                    await bot.send_audio(owner_id, file_id, caption=caption)
                elif media_type == "voice":
                    await bot.send_voice(owner_id, file_id, caption=caption)
                elif media_type == "video_note":
                    await bot.send_video_note(owner_id, file_id)
                elif media_type == "document":
                    await bot.send_document(owner_id, file_id, caption=caption)
                elif media_type == "sticker":
                    await bot.send_sticker(owner_id, file_id)
                elif media_type == "animation":
                    await bot.send_animation(owner_id, file_id, caption=caption)
            except Exception as e:
                await bot.send_message(
                    owner_id,
                    f"⚠️ <i>Не удалось переслать медиа: {e}</i>",
                    parse_mode=ParseMode.HTML
                )
    except Exception as e:
        logger.error(f"Ошибка отправки: {e}")


async def send_edited_notification(owner_id: int, old_data: dict, new_message: Message) -> None:
    """Отправляет уведомление об отредактированном сообщении."""
    is_active, _ = await check_subscription(owner_id)
    if not is_active:
        return
    
    old_text = old_data["text"] or ""
    new_text = new_message.text or new_message.caption or ""
    
    # Экранируем HTML-символы
    old_text_escaped = (old_text
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
    new_text_escaped = (new_text
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;"))
    
    # Формируем username или имя отправителя
    sender = old_data['sender']
    
    header = (
        f"🗑 <b>СООБЩЕНИЕ ИЗМЕНЕННО</b>\n"
        f"━━━━━━━━━━━\n"
        f"👤 <b>От:</b> {sender}\n"
        f"━━━━━━━━━━━\n"
        f"старое:\n"
        f"<blockquote>{old_text_escaped}</blockquote>\n\n"
        f"новое:\n"
        f"<blockquote>{new_text_escaped}</blockquote>"
    )
    
    try:
        await bot.send_message(owner_id, header, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.error(f"Ошибка отправки: {e}")


# ============ КАПЧА ============

def generate_captcha() -> tuple[str, int, list[list[InlineKeyboardButton]]]:
    """Генерирует простую математическую капчу."""
    a = random.randint(1, 10)
    b = random.randint(1, 10)
    correct = a + b
    
    # Генерируем варианты ответов
    options = [correct]
    while len(options) < 4:
        wrong = random.randint(2, 20)
        if wrong not in options:
            options.append(wrong)
    
    random.shuffle(options)
    
    buttons = []
    row = []
    for opt in options:
        row.append(InlineKeyboardButton(
            text=str(opt),
            callback_data=f"captcha_{opt}"
        ))
    buttons.append(row)
    
    question = f"🔐 <b>Подтвердите, что вы не робот</b>\n\nСколько будет <b>{a} + {b}</b>?"
    return question, correct, buttons


# ============ ОБРАБОТЧИКИ КОМАНД ============

@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    """Команда /start с поддержкой реферальных ссылок."""
    user_id = message.from_user.id
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""
    
    user = await get_user(user_id)
    
    # Парсим реферальную ссылку (например /start ref_123456)
    referrer_id = None
    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args[4:])
            # Нельзя быть своим рефералом
            if referrer_id == user_id:
                referrer_id = None
        except ValueError:
            referrer_id = None
    
    if not user:
        # Новый пользователь - показываем капчу
        question, correct, buttons = generate_captcha()
        captcha_pending[user_id] = {
            "answer": correct,
            "referrer_id": referrer_id,
            "username": username,
            "first_name": first_name
        }
        
        await message.answer(
            question,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )
        return
    
    # Существующий пользователь
    is_active, status = await check_subscription(user_id)
    
    text = (
        f"👋 <b>С возвращением, {first_name}!</b>\n\n"
        f"📊 <b>Подписка:</b> {status}\n"
    )
    
    if is_active:
        text += "\n✅ Бот активен и отслеживает чаты."
    else:
        text += "\n❌ Оформите подписку для работы бота."
    
    await message.answer(
        text, 
        parse_mode=ParseMode.HTML,
        reply_markup=get_start_keyboard(is_active)
    )


@dp.callback_query(F.data.startswith("captcha_"))
async def callback_captcha(callback: CallbackQuery) -> None:
    """Проверка капчи."""
    user_id = callback.from_user.id
    
    if user_id not in captcha_pending:
        await callback.answer("❌ Сессия истекла. Напишите /start", show_alert=True)
        return
    
    answer = int(callback.data.split("_")[1])
    captcha_data = captcha_pending[user_id]
    
    if answer != captcha_data["answer"]:
        # Неправильный ответ - новая капча
        question, correct, buttons = generate_captcha()
        captcha_pending[user_id]["answer"] = correct
        
        await callback.message.edit_text(
            f"❌ Неверно! Попробуйте ещё раз.\n\n{question}",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )
        await callback.answer("❌ Неверный ответ!")
        return
    
    # Правильный ответ - регистрируем пользователя
    await callback.answer("✅ Верно!")
    
    referrer_id = captcha_data.get("referrer_id")
    username = captcha_data.get("username", "")
    first_name = captcha_data.get("first_name", "")
    
    # Создаём пользователя
    await create_user(user_id, username, first_name, referrer_id)
    
    # Обрабатываем реферала
    referral_bonus_text = ""
    if referrer_id:
        # Проверяем есть ли Premium у нового пользователя
        has_premium = callback.from_user.is_premium or False
        bonus_given = await add_referral(referrer_id, user_id, has_premium)
        
        if bonus_given:
            referral_bonus_text = f"\n\n🎁 Вашему пригласителю начислено <b>+{REFERRAL_BONUS_DAYS} дня</b>!"
            # Уведомляем реферера
            try:
                await bot.send_message(
                    referrer_id,
                    f"🎉 <b>Новый реферал!</b>\n\n"
                    f"Пользователь перешёл по вашей ссылке и имеет Telegram Premium.\n"
                    f"Вам начислено <b>+{REFERRAL_BONUS_DAYS} дня</b> подписки!",
                    parse_mode=ParseMode.HTML
                )
            except:
                pass
        elif referrer_id:
            referral_bonus_text = "\n\n⚠️ Бонус пригласителю не начислен (нужен Telegram Premium)."
    
    # Удаляем из кэша капчи
    del captcha_pending[user_id]
    
    trial_until = datetime.now() + timedelta(days=TRIAL_DAYS)
    
    text = (
        f"✅ <b>Регистрация завершена!</b>\n\n"
        f"🎁 Вам активирован <b>бесплатный пробный период</b>!\n"
        f"📅 <b>{TRIAL_DAYS} дня</b> до {trial_until.strftime('%d.%m.%Y %H:%M')}\n\n"
        f"📋 <b>Как подключить бота:</b>\n"
        f"1️⃣ Настройки → Telegram Business\n"
        f"2️⃣ Чат-боты → Подключить этого бота\n\n"
        f"✨ Бот будет сохранять удалённые сообщения!"
        f"{referral_bonus_text}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_start_keyboard(True)
    )


@dp.message(Command("pay"))
async def cmd_pay(message: Message) -> None:
    """Команда /pay - оплата/продление звёздами."""
    user_id = message.from_user.id
    is_active, status = await check_subscription(user_id)
    
    # Определяем текст в зависимости от наличия подписки
    if is_active:
        title = "⭐ Продление подписки"
        action_text = "продление"
    else:
        title = "⭐ Подписка Message Saver"
        action_text = "подписку"
    
    # Отправляем счёт
    await bot.send_invoice(
        chat_id=user_id,
        title=title,
        description=(
            f"📦 +{SUBSCRIPTION_DAYS} дней к подписке\n"
            f"✅ Сохранение удалённых сообщений\n"
            f"✅ Отслеживание изменений\n"
            f"✅ Сохранение медиафайлов"
        ),
        payload=f"sub_{user_id}_{SUBSCRIPTION_DAYS}",
        currency="XTR",
        prices=[LabeledPrice(label=f"+{SUBSCRIPTION_DAYS} дней", amount=STARS_PRICE)],
    )
    
    if is_active:
        await message.answer(
            f"⬆️ <b>Нажмите «Оплатить» чтобы продлить!</b>\n\n"
            f"📊 Сейчас: {status}\n"
            f"➕ Добавится: <b>{SUBSCRIPTION_DAYS} дней</b>\n"
            f"💰 Цена: <b>{STARS_PRICE} ⭐</b>",
            parse_mode=ParseMode.HTML
        )
    else:
        await message.answer(
            f"⬆️ <b>Нажмите «Оплатить» в сообщении выше!</b>\n\n"
            f"💰 <b>{STARS_PRICE} ⭐</b> за {SUBSCRIPTION_DAYS} дней",
            parse_mode=ParseMode.HTML
        )


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    """Админ-панель."""
    if not is_admin(message.from_user.id):
        return
    
    stats = await get_stats()
    
    text = (
        f"👑 <b>Админ-панель</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Всего пользователей: <b>{stats['total_users']}</b>\n"
        f"✅ Активных подписок: <b>{stats['active_subs']}</b>\n"
        f"💰 Платежей всего: <b>{stats['total_payments']}</b>\n"
        f"⭐ Звёзд всего: <b>{stats['total_amount']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 Сегодня: {stats['today_payments']} платежей ({stats['today_amount']} ⭐)"
    )
    
    await message.answer(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_keyboard()
    )


@dp.message(Command("give"))
async def cmd_give(message: Message) -> None:
    """Выдать подписку: /give USER_ID DAYS"""
    if not is_admin(message.from_user.id):
        return
    
    args = message.text.split()
    if len(args) != 3:
        await message.answer(
            "📋 <b>Использование:</b>\n"
            "<code>/give USER_ID DAYS</code>\n\n"
            "Пример: <code>/give 123456789 30</code>",
            parse_mode=ParseMode.HTML
        )
        return
    
    try:
        target_id = int(args[1])
        days = int(args[2])
    except ValueError:
        await message.answer("❌ Неверный формат")
        return
    
    user = await get_user(target_id)
    if not user:
        await message.answer(f"❌ Пользователь {target_id} не найден")
        return
    
    new_until = await extend_subscription(target_id, days)
    await add_payment(target_id, 0, f"admin_gift_{days}d")
    
    await message.answer(
        f"✅ Подписка выдана!\n"
        f"👤 ID: <code>{target_id}</code>\n"
        f"📅 До: {new_until.strftime('%d.%m.%Y %H:%M')}",
        parse_mode=ParseMode.HTML
    )
    
    try:
        await bot.send_message(
            target_id,
            f"🎁 Вам выдана подписка на <b>{days} дней</b>!\n"
            f"📅 Активна до {new_until.strftime('%d.%m.%Y')}",
            parse_mode=ParseMode.HTML
        )
    except:
        pass


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message) -> None:
    """Рассылка: /broadcast текст"""
    if not is_admin(message.from_user.id):
        return
    
    text = message.text.replace("/broadcast", "", 1).strip()
    if not text:
        await message.answer(
            "📋 <b>Использование:</b>\n"
            "<code>/broadcast Текст сообщения</code>",
            parse_mode=ParseMode.HTML
        )
        return
    
    status_msg = await message.answer("📤 Начинаю рассылку...")
    
    sent, failed = await send_broadcast(message.from_user.id, text)
    
    await status_msg.edit_text(
        f"✅ <b>Рассылка завершена!</b>\n\n"
        f"📨 Отправлено: {sent}\n"
        f"❌ Ошибок: {failed}",
        parse_mode=ParseMode.HTML
    )


@dp.message(Command("user"))
async def cmd_user(message: Message) -> None:
    """Информация о пользователе: /user USER_ID"""
    if not is_admin(message.from_user.id):
        return
    
    args = message.text.split()
    if len(args) != 2:
        await message.answer(
            "📋 <b>Использование:</b>\n<code>/user USER_ID</code>",
            parse_mode=ParseMode.HTML
        )
        return
    
    try:
        target_id = int(args[1])
    except ValueError:
        await message.answer("❌ Неверный ID")
        return
    
    user = await get_user(target_id)
    if not user:
        await message.answer(f"❌ Пользователь не найден")
        return
    
    is_active, status = await check_subscription(target_id)
    
    text = (
        f"👤 <b>Пользователь</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"📛 Имя: {user['first_name']}\n"
        f"👤 Username: @{user['username'] or 'нет'}\n"
        f"📅 Регистрация: {user['registered_at'][:10]}\n"
        f"📊 Подписка: {status}\n"
        f"🚫 Заблокирован: {'Да' if user['is_blocked'] else 'Нет'}"
    )
    
    await message.answer(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_user_keyboard(target_id)
    )


# ============ CALLBACK ОБРАБОТЧИКИ ============

@dp.callback_query(F.data == "back_to_main")
async def callback_back_main(callback: CallbackQuery) -> None:
    """Вернуться в главное меню."""
    user_id = callback.from_user.id
    is_active, status = await check_subscription(user_id)
    
    text = (
        f"🏠 <b>Главное меню</b>\n\n"
        f"📊 <b>Подписка:</b> {status}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_start_keyboard(is_active)
    )
    await callback.answer()


@dp.callback_query(F.data == "referrals")
async def callback_referrals(callback: CallbackQuery) -> None:
    """Реферальная программа."""
    user_id = callback.from_user.id
    bot_info = await bot.get_me()
    ref_link = f"https://t.me/{bot_info.username}?start=ref_{user_id}"
    
    # Получаем статистику рефералов
    stats = await get_referral_stats(user_id)
    
    text = (
        f"👥 <b>Реферальная программа</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🔗 <b>Ваша реферальная ссылка:</b>\n"
        f"<code>{ref_link}</code>\n\n"
        f"📊 <b>Ваша статистика:</b>\n"
        f"👤 Всего приглашено: <b>{stats['total']}</b>\n"
        f"⭐ С Premium: <b>{stats['with_bonus']}</b>\n"
        f"🎁 Получено дней: <b>{stats['bonus_days']}</b>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📋 <b>Условия:</b>\n"
        f"• За каждого приглашённого — <b>+{REFERRAL_BONUS_DAYS} дня</b>\n"
        f"• Бонус начисляется только если у приглашённого есть <b>Telegram Premium</b>\n"
        f"• Приглашённый должен пройти регистрацию в боте\n\n"
        f"💡 <i>Отправьте ссылку друзьям с Premium!</i>"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="📋 Скопировать ссылку",
                callback_data="copy_ref_link"
            )],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")]
        ])
    )
    await callback.answer()


@dp.callback_query(F.data == "copy_ref_link")
async def callback_copy_ref_link(callback: CallbackQuery) -> None:
    """Подсказка о копировании ссылки."""
    await callback.answer(
        "💡 Нажмите на ссылку в сообщении и удерживайте, чтобы скопировать",
        show_alert=True
    )


@dp.callback_query(F.data == "my_status")
async def callback_my_status(callback: CallbackQuery) -> None:
    """Статус подписки."""
    user_id = callback.from_user.id
    is_active, status = await check_subscription(user_id)
    
    emoji = "✅" if is_active else "❌"
    
    text = (
        f"📊 <b>Ваш статус</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{emoji} <b>Подписка:</b> {status}\n\n"
    )
    
    if is_active:
        text += "✅ Бот активно отслеживает ваши чаты."
        keyboard = [
            [InlineKeyboardButton(
                text=f"⭐ Продлить (+{SUBSCRIPTION_DAYS} дней)", 
                callback_data="pay_stars"
            )],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")]
        ]
    else:
        text += "❌ Оформите подписку для работы бота."
        keyboard = [
            [InlineKeyboardButton(
                text=f"⭐ Оплатить {STARS_PRICE} звёзд", 
                callback_data="pay_stars"
            )],
            [InlineKeyboardButton(text="💳 Другие способы", callback_data="buy_menu")],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_main")]
        ]
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard)
    )
    await callback.answer()


@dp.callback_query(F.data == "buy_menu")
async def callback_buy_menu(callback: CallbackQuery) -> None:
    """Меню покупки."""
    text = (
        f"💳 <b>Покупка подписки</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📦 <b>Подписка на {SUBSCRIPTION_DAYS} дней</b>\n"
        f"💰 <b>Цена:</b> {STARS_PRICE} ⭐\n\n"
        f"Выберите способ оплаты:"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_subscription_keyboard()
    )
    await callback.answer()


from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from aiogram import types  # Убедись, что импортируешь types

@dp.callback_query(F.data == "buy_loop")
async def callback_buy_menu(callback: types.CallbackQuery) -> None:
    """Меню выбора способа оплаты с кнопками в разных рядах."""
    
    # Создаем кнопки
    button_1 = types.InlineKeyboardButton(text="Оплата картой", callback_data="payment_qr")
    button_2 = types.InlineKeyboardButton(text="Оплата Telegram Stars", callback_data="pay_stars")

    # Создаем клавиатуру с кнопками в разных рядах
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[  # Это список списков, где каждый подсписок — это отдельный ряд
            [button_1],  # Первая кнопка в первом ряду
            [button_2]   # Вторая кнопка во втором ряду
        ]
    )
    
    # Отправляем сообщение с выбором способа оплаты
    await callback.message.edit_text(
        "Выберите способ оплаты:",  # Текст сообщения
        parse_mode="HTML",  # Просто передаем строку "HTML"
        reply_markup=keyboard  # Прикрепляем инлайн клавиатуру
    )
    await callback.answer()



from aiogram import types

@dp.callback_query(F.data == "payment_qr")
async def callback_pay_card(callback: types.CallbackQuery) -> None:
    """Сообщение для оплаты картой с инлайн кнопкой."""
    
    user_id = callback.from_user.id  # ID пользователя, который нажал кнопку
    user_name = callback.from_user.full_name  # Полное имя пользователя
    user_username = callback.from_user.username  # Юзернейм пользователя (если есть)

    # Номер карты для оплаты
    card_number = "20145454"

    # Создание кнопки "Я оплатил"
    button = types.InlineKeyboardButton(text="Я оплатил", callback_data="payment_done")

    # Создание клавиатуры с этой кнопкой
    keyboard = types.InlineKeyboardMarkup(inline_keyboard=[[button]])

    # Отправляем сообщение с номером карты и кнопкой
    await callback.message.edit_text(
        f"Для оплаты, пожалуйста, используйте карту: <b>{card_number}</b>\n\n"
        f"Нажмите на кнопку, когда завершите оплату.",
        parse_mode="HTML",  # Прямо передаем строку "HTML" вместо types.ParseMode.HTML
        reply_markup=keyboard  # Прикрепляем инлайн клавиатуру
    )
    await callback.answer()

# Обработка нажатия на кнопку "Я оплатил"
@dp.callback_query(F.data == "payment_done")
async def payment_done(callback: types.CallbackQuery) -> None:
    """Обработка нажатия на кнопку 'Я оплатил'."""
    
    # Данные пользователя
    user_id = callback.from_user.id
    user_name = callback.from_user.full_name
    user_username = callback.from_user.username  # Можно использовать для отправки администратору
    
    # Получаем ID администратора (можно указать конкретного администратора или из конфигурации)
    admin_id = 5962220451  # Замените на настоящий ID администратора
    
    # Сообщение для администратора
    admin_message = (
        f"Пользователь {user_name} (@{user_username}) оплатил через карту.\n"
        f"ID пользователя: {user_id}\n"
        f"Номер карты: 20145454\n"
    )

    # Отправляем информацию администратору
    await bot.send_message(admin_id, admin_message)


    # Оповещаем пользователя о завершении процесса
    await callback.message.answer("Спасибо за оплату! Мы получили ваш запрос и скоро его обработаем. "
    "Поддержка @ere_smin")



@dp.callback_query(F.data == "pay_stars")
async def callback_pay_stars(callback: CallbackQuery) -> None:
    """Оплата/продление звёздами Telegram."""
    await callback.answer()
    
    user_id = callback.from_user.id
    is_active, status = await check_subscription(user_id)
    
    # Текст зависит от наличия подписки
    if is_active:
        title = "⭐ Продление подписки"
        desc_first = f"➕ +{SUBSCRIPTION_DAYS} дней к подписке"
    else:
        title = "⭐ Подписка Message Saver"
        desc_first = f"📦 Подписка на {SUBSCRIPTION_DAYS} дней"
    
    # Отправляем счёт на оплату звёздами
    await bot.send_invoice(
        chat_id=user_id,
        title=title,
        description=(
            f"{desc_first}\n"
            f"✅ Сохранение удалённых сообщений\n"
            f"✅ Отслеживание изменений\n"
        ),
        payload=f"sub_{user_id}_{SUBSCRIPTION_DAYS}",
        currency="XTR",  # Telegram Stars
        prices=[LabeledPrice(label=f"+{SUBSCRIPTION_DAYS} дней", amount=STARS_PRICE)],
    )
    
    # Дополнительное сообщение
    if is_active:
        await callback.message.answer(
            f"⬆️ <b>Нажмите «Оплатить» для продления!</b>\n\n"
            f"📊 Сейчас: {status}\n"
            f"➕ Добавится: <b>+{SUBSCRIPTION_DAYS} дней</b>\n"
            f"💰 Цена: <b>{STARS_PRICE} ⭐</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=get_payment_keyboard()
        )
    else:
        await callback.message.answer(
            f"⬆️ <b>Нажмите «Оплатить» выше</b>\n\n"
            f"💰 Стоимость: <b>{STARS_PRICE} ⭐</b>\n"
            f"📦 Период: <b>{SUBSCRIPTION_DAYS} дней</b>\n\n"
            f"<i>Оплата через Telegram Stars — безопасно!</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=get_payment_keyboard()
        )


@dp.callback_query(F.data == "contact_seller")
async def callback_contact_seller(callback: CallbackQuery) -> None:
    """Контакт продавца."""
    text = (
        f"💬 <b>Покупка через продавца</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Напишите пользователю <b>{SUPPORT_USERNAME}</b> для покупки подписки."
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"💬 Написать {SUPPORT_USERNAME}",
                url=f"https://t.me/{SUPPORT_USERNAME.replace('@', '')}"
            )],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="buy_menu")],
        ])
    )
    await callback.answer()


@dp.callback_query(F.data == "help")
async def callback_help(callback: CallbackQuery) -> None:
    """Помощь."""
    text = (
        f"❓ <b>Помощь</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>Как подключить бота:</b>\n"
        f"1. Откройте Настройки Telegram\n"
        f"2. Telegram Business → Чат-боты\n"
        f"3. Подключите этого бота\n\n"
        f"<b>Что делает бот:</b>\n"
        f"🗑 Сохраняет удалённые сообщения\n"
        f"✏️ Показывает изменённые сообщения\n"
        f"📷 Сохраняет удалённые медиа\n\n"
        f"<b>Поддержка:</b> {SUPPORT_USERNAME}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_back_keyboard()
    )
    await callback.answer()


@dp.callback_query(F.data == "about")
async def callback_about(callback: CallbackQuery) -> None:
    """О боте."""
    text = (
        f"📖 <b>О боте</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>Message Saver</b> — бот для сохранения\n"
        f"удалённых и изменённых сообщений.\n\n"
        f"⭐ Требуется Telegram Premium\n"
        f"🔒 Ваши данные в безопасности\n"
        f"💬 Работает в личных чатах\n\n"
        f"Контакт: {SUPPORT_USERNAME}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_back_keyboard()
    )
    await callback.answer()


# ============ АДМИН CALLBACKS ============

@dp.callback_query(F.data == "admin_stats")
async def callback_admin_stats(callback: CallbackQuery) -> None:
    """Статистика для админа."""
    if not is_admin(callback.from_user.id):
        await callback.answer("❌ Нет доступа", show_alert=True)
        return
    
    stats = await get_stats()
    
    text = (
        f"📊 <b>Статистика</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Пользователей: <b>{stats['total_users']}</b>\n"
        f"✅ Активных: <b>{stats['active_subs']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 Платежей: <b>{stats['total_payments']}</b>\n"
        f"⭐ Всего звёзд: <b>{stats['total_amount']}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 Сегодня: {stats['today_payments']} ({stats['today_amount']} ⭐)"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_keyboard()
    )
    await callback.answer()


@dp.callback_query(F.data == "admin_users")
async def callback_admin_users(callback: CallbackQuery) -> None:
    """Список пользователей."""
    if not is_admin(callback.from_user.id):
        await callback.answer("❌ Нет доступа", show_alert=True)
        return
    
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users ORDER BY registered_at DESC LIMIT 10"
        ) as cursor:
            rows = await cursor.fetchall()
    
    text = "👥 <b>Последние пользователи</b>\n\n"
    
    buttons = []
    for row in rows:
        user = dict(row)
        is_active, _ = await check_subscription(user["user_id"])
        emoji = "✅" if is_active else "❌"
        text += f"{emoji} <code>{user['user_id']}</code> - @{user['username'] or 'нет'}\n"
        buttons.append([InlineKeyboardButton(
            text=f"{emoji} {user['user_id']} - {user['first_name'][:15]}",
            callback_data=f"view_user_{user['user_id']}"
        )])
    
    buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back_to_admin")])
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("view_user_"))
async def callback_view_user(callback: CallbackQuery) -> None:
    """Просмотр пользователя."""
    if not is_admin(callback.from_user.id):
        return
    
    user_id = int(callback.data.split("_")[2])
    user = await get_user(user_id)
    
    if not user:
        await callback.answer("Пользователь не найден", show_alert=True)
        return
    
    is_active, status = await check_subscription(user_id)
    
    text = (
        f"👤 <b>Пользователь</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <code>{user['user_id']}</code>\n"
        f"📛 {user['first_name']}\n"
        f"👤 @{user['username'] or 'нет'}\n"
        f"📊 {status}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_user_keyboard(user_id)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("give_"))
async def callback_give_sub(callback: CallbackQuery) -> None:
    """Выдать подписку."""
    if not is_admin(callback.from_user.id):
        return
    
    parts = callback.data.split("_")
    user_id = int(parts[1])
    days = int(parts[2])
    
    new_until = await extend_subscription(user_id, days)
    await add_payment(user_id, 0, f"admin_{days}d")
    
    await callback.answer(f"✅ Выдано {days} дней!", show_alert=True)
    
    try:
        await bot.send_message(
            user_id,
            f"🎁 Вам выдана подписка на <b>{days} дней</b>!",
            parse_mode=ParseMode.HTML
        )
    except:
        pass
    
    # Обновляем сообщение
    user = await get_user(user_id)
    is_active, status = await check_subscription(user_id)
    
    text = (
        f"👤 <b>Пользователь</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <code>{user['user_id']}</code>\n"
        f"📛 {user['first_name']}\n"
        f"👤 @{user['username'] or 'нет'}\n"
        f"📊 {status}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_user_keyboard(user_id)
    )


@dp.callback_query(F.data.startswith("remove_sub_"))
async def callback_remove_sub(callback: CallbackQuery) -> None:
    """Убрать подписку."""
    if not is_admin(callback.from_user.id):
        return
    
    user_id = int(callback.data.split("_")[2])
    await remove_subscription(user_id)
    
    await callback.answer("❌ Подписка убрана", show_alert=True)
    
    user = await get_user(user_id)
    is_active, status = await check_subscription(user_id)
    
    text = (
        f"👤 <b>Пользователь</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <code>{user['user_id']}</code>\n"
        f"📛 {user['first_name']}\n"
        f"📊 {status}"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_user_keyboard(user_id)
    )


@dp.callback_query(F.data.startswith("block_"))
async def callback_block_user(callback: CallbackQuery) -> None:
    """Заблокировать пользователя."""
    if not is_admin(callback.from_user.id):
        return
    
    user_id = int(callback.data.split("_")[1])
    await block_user(user_id)
    await callback.answer("🚫 Пользователь заблокирован", show_alert=True)


@dp.callback_query(F.data.startswith("unblock_"))
async def callback_unblock_user(callback: CallbackQuery) -> None:
    """Разблокировать пользователя."""
    if not is_admin(callback.from_user.id):
        return
    
    user_id = int(callback.data.split("_")[1])
    await unblock_user(user_id)
    await callback.answer("✅ Пользователь разблокирован", show_alert=True)


@dp.callback_query(F.data == "admin_broadcast")
async def callback_admin_broadcast(callback: CallbackQuery) -> None:
    """Инструкция по рассылке."""
    if not is_admin(callback.from_user.id):
        return
    
    text = (
        f"📢 <b>Рассылка</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Для рассылки используйте команду:\n"
        f"<code>/broadcast Ваш текст</code>\n\n"
        f"Поддерживается HTML-разметка."
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_keyboard()
    )
    await callback.answer()


@dp.callback_query(F.data == "admin_notify")
async def callback_admin_notify(callback: CallbackQuery) -> None:
    """Запустить проверку уведомлений вручную."""
    if not is_admin(callback.from_user.id):
        return
    
    await callback.answer("🔔 Проверяю подписки...")
    await check_expiring_subscriptions()
    await callback.message.answer("✅ Проверка завершена!")


@dp.callback_query(F.data == "back_to_admin")
async def callback_back_admin(callback: CallbackQuery) -> None:
    """Вернуться в админ-панель."""
    if not is_admin(callback.from_user.id):
        return
    
    stats = await get_stats()
    
    text = (
        f"👑 <b>Админ-панель</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Пользователей: <b>{stats['total_users']}</b>\n"
        f"✅ Активных: <b>{stats['active_subs']}</b>"
    )
    
    await callback.message.edit_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_admin_keyboard()
    )
    await callback.answer()


# ============ ОПЛАТА ============

@dp.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    """Подтверждение платежа."""
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    """Успешная оплата."""
    user_id = message.from_user.id
    payment = message.successful_payment
    
    # Проверяем была ли подписка до оплаты
    user = await get_user(user_id)
    had_subscription = False
    if user and user["subscription_until"]:
        old_until = datetime.fromisoformat(user["subscription_until"])
        had_subscription = old_until > datetime.now()
    
    await add_payment(user_id, payment.total_amount, "stars")
    new_until = await extend_subscription(user_id, SUBSCRIPTION_DAYS)
    
    if had_subscription:
        text = (
            f"✅ <b>Подписка продлена!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"➕ Добавлено: <b>+{SUBSCRIPTION_DAYS} дней</b>\n"
            f"📅 Теперь до: <b>{new_until.strftime('%d.%m.%Y %H:%M')}</b>\n\n"
            f"Спасибо за продление! 🎉"
        )
    else:
        text = (
            f"✅ <b>Подписка активирована!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📦 Период: <b>{SUBSCRIPTION_DAYS} дней</b>\n"
            f"📅 До: <b>{new_until.strftime('%d.%m.%Y %H:%M')}</b>\n\n"
            f"Спасибо за покупку! 🎉"
        )
    
    await message.answer(
        text, 
        parse_mode=ParseMode.HTML,
        reply_markup=get_back_keyboard()
    )
    
    # Уведомляем админов
    action = "продление" if had_subscription else "покупка"
    for admin_id in ADMIN_IDS:
        if admin_id:
            try:
                await bot.send_message(
                    admin_id,
                    f"💰 <b>Новая оплата ({action})!</b>\n"
                    f"👤 {message.from_user.first_name} (@{message.from_user.username})\n"
                    f"🆔 <code>{user_id}</code>\n"
                    f"⭐ {payment.total_amount} звёзд\n"
                    f"📅 До: {new_until.strftime('%d.%m.%Y')}",
                    parse_mode=ParseMode.HTML
                )
            except:
                pass


# ============ БИЗНЕС ОБРАБОТЧИКИ ============

@dp.business_connection()
async def on_business_connection(event: BusinessConnection) -> None:
    """Подключение бизнес-аккаунта."""
    user_id = event.user.id
    is_active, status = await check_subscription(user_id)
    
    if event.is_enabled:
        if is_active:
            business_connections[event.id] = user_id
            logger.info(f"✅ Бизнес: {event.user.first_name} ({user_id})")
            
            try:
                await bot.send_message(
                    user_id,
                    f"🔗 <b>Бот подключен!</b>\n\n"
                    f"📊 Подписка: {status}\n"
                    f"✅ Отслеживание активно!",
                    parse_mode=ParseMode.HTML
                )
            except:
                pass
        else:
            try:
                await bot.send_message(
                    user_id,
                    f"⚠️ <b>Нет активной подписки!</b>\n\n"
                    f"Оформите подписку для работы бота.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=get_subscription_keyboard()
                )
            except:
                pass
    else:
        if event.id in business_connections:
            del business_connections[event.id]
        if event.id in message_cache:
            del message_cache[event.id]


@dp.business_message()
async def on_business_message(message: Message) -> None:
    """Сообщения в бизнес-чатах."""
    if not message.business_connection_id:
        return
    
    conn_id = message.business_connection_id
    owner_id = business_connections.get(conn_id)
    
    # Если owner_id не найден (после перезапуска бота), получаем через API
    if not owner_id:
        try:
            connection = await bot.get_business_connection(conn_id)
            owner_id = connection.user.id
            business_connections[conn_id] = owner_id
            logger.info(f"🔄 Восстановлено подключение: {connection.user.first_name} ({owner_id})")
        except Exception as e:
            logger.error(f"Ошибка получения business_connection: {e}")
            return
    
    is_active, _ = await check_subscription(owner_id)
    if not is_active:
        return
    
    cache_message(conn_id, message)


@dp.edited_business_message()
async def on_edited_business_message(message: Message) -> None:
    """Редактирование в бизнес-чатах."""
    if not message.business_connection_id:
        return
    
    conn_id = message.business_connection_id
    chat_id = message.chat.id
    msg_id = message.message_id
    
    owner_id = business_connections.get(conn_id)
    
    # Если owner_id не найден (после перезапуска бота), получаем через API
    if not owner_id:
        try:
            connection = await bot.get_business_connection(conn_id)
            owner_id = connection.user.id
            business_connections[conn_id] = owner_id
        except Exception:
            return
    
    if conn_id in message_cache and chat_id in message_cache[conn_id]:
        if msg_id in message_cache[conn_id][chat_id]:
            old_data = message_cache[conn_id][chat_id][msg_id]
            old_text = old_data["text"]
            new_text = message.text or message.caption or ""
            
            if old_text != new_text:
                await send_edited_notification(owner_id, old_data, message)
    
    cache_message(conn_id, message)


@dp.deleted_business_messages()
async def on_deleted_business_messages(event: BusinessMessagesDeleted) -> None:
    """Удаление в бизнес-чатах."""
    conn_id = event.business_connection_id
    chat_id = event.chat.id
    
    owner_id = business_connections.get(conn_id)
    
    # Если owner_id не найден (после перезапуска бота), получаем через API
    if not owner_id:
        try:
            connection = await bot.get_business_connection(conn_id)
            owner_id = connection.user.id
            business_connections[conn_id] = owner_id
        except Exception:
            return
    
    for msg_id in event.message_ids:
        if conn_id in message_cache and chat_id in message_cache[conn_id]:
            if msg_id in message_cache[conn_id][chat_id]:
                cached_data = message_cache[conn_id][chat_id][msg_id]
                await send_deleted_notification(owner_id, cached_data)
                del message_cache[conn_id][chat_id][msg_id]


# ============ ЗАПУСК ============

async def main() -> None:
    """Главная функция."""
    print("=" * 50)
    print("🚀 Message Saver Bot")
    print("=" * 50)
    
    if not BOT_TOKEN:
        print("❌ Заполните BOT_TOKEN!")
        return
    
    await init_db()
    print("✅ База данных готова")
    
    # Запускаем планировщик уведомлений
    scheduler.add_job(
        check_expiring_subscriptions,
        IntervalTrigger(hours=6),  # Каждые 6 часов
        id="check_subscriptions",
        replace_existing=True
    )
    scheduler.start()
    print("✅ Планировщик запущен")
    
    print("-" * 50)
    print("📝 Команды пользователей:")
    print("   /start - Главное меню")
    print("   /pay   - Быстрая оплата звёздами")
    print("-" * 50)
    print("👑 Админ-команды:")
    print("   /admin - Панель управления")
    print("   /give USER_ID DAYS - Выдать подписку")
    print("   /user USER_ID - Инфо о пользователе")
    print("   /broadcast TEXT - Рассылка")
    print("-" * 50)
    print("👀 Бот запущен!")
    
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n👋 Бот остановлен")
