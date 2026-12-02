import asyncio
import io
import logging
import os
from collections import defaultdict
from datetime import datetime
from typing import Set, Dict, Optional

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BufferedInputFile,
    TelegramObject,
)
from dotenv import load_dotenv

import database as db

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("photo_vault_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_PASSWORD = os.getenv("BOT_PASSWORD", "").strip()

BOT_MESSAGES: Dict[int, Set[int]] = defaultdict(set)


def parse_allowed_ids() -> Set[int]:
    raw = os.getenv("ALLOWED_IDS", "").strip()
    ids: Set[int] = set()
    if not raw:
        return ids
    for part in raw.split("-"):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids


ALLOWED_IDS = parse_allowed_ids()


class BotStates(StatesGroup):
    waiting_custom_seconds = State()


def format_bytes(size: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != "Б" else f"{size} {unit}"
        size /= 1024
    return f"{size:.1f} ТБ"


async def _delete_message_later(bot: Bot, chat_id: int, message_id: int, delay: int) -> None:
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass
    finally:
        BOT_MESSAGES[chat_id].discard(message_id)


def schedule_bot_message(bot: Bot, chat_id: int, message_id: int, delay: int) -> None:
    BOT_MESSAGES[chat_id].add(message_id)
    if delay > 0:
        asyncio.create_task(_delete_message_later(bot, chat_id, message_id, delay))


def schedule_user_message(bot: Bot, chat_id: int, message_id: int, delay: int) -> None:
    if delay > 0:
        asyncio.create_task(_delete_message_later(bot, chat_id, message_id, delay))


async def smart_answer(
    message: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = "HTML",
) -> Message:
    user = await db.get_user(message.from_user.id)
    delay = user["auto_delete_seconds"]
    if user["delete_user_messages"]:
        schedule_user_message(message.bot, message.chat.id, message.message_id, delay)
    sent = await message.bot.send_message(
        chat_id=message.chat.id,
        text=text,
        reply_markup=reply_markup,
        parse_mode=parse_mode,
    )
    schedule_bot_message(message.bot, sent.chat.id, sent.message_id, delay)
    return sent


async def smart_send_photo(
    bot: Bot,
    chat_id: int,
    user_id: int,
    photo: BufferedInputFile,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Message:
    user = await db.get_user(user_id)
    delay = user["auto_delete_seconds"]
    sent = await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=caption,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )
    schedule_bot_message(bot, sent.chat.id, sent.message_id, delay)
    return sent


async def smart_send_document(
    bot: Bot,
    chat_id: int,
    user_id: int,
    document: BufferedInputFile,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Message:
    user = await db.get_user(user_id)
    delay = user["auto_delete_seconds"]
    sent = await bot.send_document(
        chat_id=chat_id,
        document=document,
        caption=caption,
        reply_markup=reply_markup,
        parse_mode="HTML",
    )
    schedule_bot_message(bot, sent.chat.id, sent.message_id, delay)
    return sent


# --- КЛАВИАТУРЫ ---

def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🖼 Мои фото (БД)", callback_data="gallery:0"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="stats"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Настройки автоудаления", callback_data="settings"),
            ],
            [
                InlineKeyboardButton(text="🧹 Очистить чат сейчас", callback_data="wipe_chat"),
                InlineKeyboardButton(text="🔒 Заблокировать", callback_data="lock_session"),
            ],
        ]
    )


def settings_kb(auto_delete_sec: int, delete_user_msgs: bool) -> InlineKeyboardMarkup:
    presets = [0, 5, 10, 30, 60, 300]
    preset_buttons = []
    for sec in presets:
        label = "Выкл" if sec == 0 else f"{sec}с"
        if sec == auto_delete_sec:
            label = f"✅ {label}"
        preset_buttons.append(InlineKeyboardButton(text=label, callback_data=f"set_timer:{sec}"))

    user_msg_status = "ВКЛ ✅" if delete_user_msgs else "ВЫКЛ ❌"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            preset_buttons[:3],
            preset_buttons[3:],
            [
                InlineKeyboardButton(
                    text="✏️ Указать своё время (в секундах)",
                    callback_data="custom_timer",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"Удалять и мои сообщения: {user_msg_status}",
                    callback_data="toggle_user_msgs",
                )
            ],
            [
                InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu"),
            ],
        ]
    )


def gallery_item_kb(photo_id: int, offset: int, total: int) -> InlineKeyboardMarkup:
    nav_row = []
    if offset > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"gallery:{offset - 1}"))
    nav_row.append(InlineKeyboardButton(text=f"{offset + 1} / {total}", callback_data="noop"))
    if offset + 1 < total:
        nav_row.append(InlineKeyboardButton(text="След. ➡️", callback_data=f"gallery:{offset + 1}"))

    return InlineKeyboardMarkup(
        inline_keyboard=[
            nav_row,
            [
                InlineKeyboardButton(text="📥 Скачать файлом", callback_data=f"download:{photo_id}"),
                InlineKeyboardButton(text="🗑 Удалить фото", callback_data=f"del_photo:{photo_id}:{offset}"),
            ],
            [
                InlineKeyboardButton(text="⚠️ Удалить ВСЕ фото", callback_data="confirm_del_all"),
            ],
            [
                InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu"),
            ],
        ]
    )


# --- MIDDLEWARE БЕЗОПАСНОСТИ ---

class AccessAndAuthMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = None
        if isinstance(event, Message) and event.from_user:
            user = event.from_user
        elif isinstance(event, CallbackQuery) and event.from_user:
            user = event.from_user

        if not user:
            return

        if ALLOWED_IDS and user.id not in ALLOWED_IDS:
            logger.warning(f"Отклонен доступ для неавторизованного ID: {user.id}")
            return

        clean_password = BOT_PASSWORD.strip().strip('"').strip("'")

        if clean_password:
            db_user = await db.get_user(user.id)
            if not db_user["is_authenticated"]:
                if isinstance(event, Message) and event.text:
                    entered = event.text.strip()

                    # Команду /start не считаем попыткой ввода пароля
                    if entered.startswith("/start"):
                        msg = await event.bot.send_message(
                            chat_id=event.chat.id,
                            text="🔒 <b>Бот защищён паролем.</b>\nВведите пароль для доступа:",
                            parse_mode="HTML",
                        )
                        schedule_bot_message(event.bot, msg.chat.id, msg.message_id, 30)
                        return

                    if entered == clean_password:
                        await db.set_user_authenticated(user.id, True)
                        logger.info(f"Пользователь {user.id} успешно вошёл по паролю.")
                        try:
                            await event.delete()
                        except Exception:
                            pass
                        try:
                            await smart_answer(
                                event,
                                "🔓 <b>Доступ разрешён!</b>\n\n"
                                "Отправь мне любое фото (или фото файлом), и я сохраню его в PostgreSQL.",
                                reply_markup=main_menu_kb(),
                            )
                        except Exception as e:
                            logger.exception(f"Ошибка отправки меню после входа: {e}")
                            await event.bot.send_message(
                                chat_id=event.chat.id,
                                text="🔓 Доступ разрешён! Отправь фото для сохранения.",
                                reply_markup=main_menu_kb(),
                            )
                        return
                    else:
                        logger.warning(
                            f"Неверный пароль от {user.id} (введено символов: {len(entered)}, ожидалось: {len(clean_password)})"
                        )
                        try:
                            await event.delete()
                        except Exception:
                            pass
                        msg = await event.bot.send_message(
                            chat_id=event.chat.id,
                            text="❌ <b>Неверный пароль.</b> Попробуй ещё раз:",
                            parse_mode="HTML",
                        )
                        schedule_bot_message(event.bot, msg.chat.id, msg.message_id, 15)
                        return

                elif isinstance(event, CallbackQuery):
                    await event.answer("🔒 Сначала введите пароль в чат!", show_alert=True)
                    return
                else:
                    msg = await event.bot.send_message(
                        chat_id=event.chat.id,
                        text="🔒 Сначала введите пароль текстом!",
                    )
                    schedule_bot_message(event.bot, msg.chat.id, msg.message_id, 15)
                    return

        return await handler(event, data)


dp = Dispatcher(storage=MemoryStorage())
dp.message.middleware(AccessAndAuthMiddleware())
dp.callback_query.middleware(AccessAndAuthMiddleware())


# --- ОБРАБОТЧИКИ ---

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user = await db.get_user(message.from_user.id)
    timer_text = (
        f"через <b>{user['auto_delete_seconds']} сек.</b>"
        if user["auto_delete_seconds"] > 0
        else "<b>выключено</b>"
    )
    await smart_answer(
        message,
        "🗄 <b>Приватное фото-хранилище Railway</b>\n\n"
        "• Отправь одно или несколько фото — они сразу запишутся в БД.\n"
        "• Можно отправлять как обычное фото, так и <b>файлом (без сжатия)</b>.\n"
        f"• Автоудаление сообщений бота: {timer_text}",
        reply_markup=main_menu_kb(),
    )


@dp.message(Command("lock"))
async def cmd_lock(message: Message, state: FSMContext):
    await state.clear()
    await db.set_user_authenticated(message.from_user.id, False)
    await smart_answer(message, "🔒 Сессия заблокирована. Для входа снова потребуется пароль.")


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data == "main_menu")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    user = await db.get_user(callback.from_user.id)
    timer_text = (
        f"через <b>{user['auto_delete_seconds']} сек.</b>"
        if user["auto_delete_seconds"] > 0
        else "<b>выключено</b>"
    )
    text = (
        "🗄 <b>Главное меню хранилища</b>\n\n"
        "Отправь фото в этот чат, чтобы сохранить его в базу данных.\n"
        f"⏱ Таймер автоудаления: {timer_text}"
    )
    try:
        await callback.message.edit_text(text, reply_markup=main_menu_kb(), parse_mode="HTML")
    except Exception:
        await smart_answer(callback.message, text, reply_markup=main_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "lock_session")
async def cb_lock_session(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await db.set_user_authenticated(callback.from_user.id, False)
    try:
        await callback.message.delete()
    except Exception:
        pass
    msg = await callback.bot.send_message(
        chat_id=callback.message.chat.id,
        text="🔒 <b>Бот заблокирован.</b> Введите пароль для продолжения:",
        parse_mode="HTML",
    )
    schedule_bot_message(callback.bot, msg.chat.id, msg.message_id, 15)
    await callback.answer("Заблокировано")


@dp.callback_query(F.data == "wipe_chat")
async def cb_wipe_chat(callback: CallbackQuery):
    chat_id = callback.message.chat.id
    msg_ids = list(BOT_MESSAGES.get(chat_id, set()))
    deleted_count = 0
    for mid in msg_ids:
        try:
            await callback.bot.delete_message(chat_id=chat_id, message_id=mid)
            deleted_count += 1
        except Exception:
            pass
        finally:
            BOT_MESSAGES[chat_id].discard(mid)

    try:
        await callback.message.delete()
    except Exception:
        pass

    await callback.answer(f"🧹 Удалено сообщений бота: {deleted_count}")


@dp.callback_query(F.data == "stats")
async def cb_stats(callback: CallbackQuery):
    stats = await db.get_photos_stats(callback.from_user.id)
    user = await db.get_user(callback.from_user.id)
    text = (
        "📊 <b>Статистика базы данных</b>\n\n"
        f"🖼 Сохранено фото: <b>{stats['total_count']} шт.</b>\n"
        f"💾 Занято в PostgreSQL: <b>{format_bytes(stats['total_bytes'])}</b>\n"
        f"⏱ Автоудаление сообщений: <b>{user['auto_delete_seconds']} сек.</b>\n"
        f"🗑 Удалять сообщения юзера: <b>{'Да' if user['delete_user_messages'] else 'Нет'}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")]]
    )
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await smart_answer(callback.message, text, reply_markup=kb)
    await callback.answer()


# --- НАСТРОЙКИ АВТОУДАЛЕНИЯ ---

@dp.callback_query(F.data == "settings")
async def cb_settings(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    user = await db.get_user(callback.from_user.id)
    sec = user["auto_delete_seconds"]
    status_str = f"через <b>{sec} сек.</b>" if sec > 0 else "<b>ВЫКЛЮЧЕНО</b>"
    text = (
        "⚙️ <b>Настройки автоудаления</b>\n\n"
        f"Текущий таймер: {status_str}\n"
        "После отправки любого сообщения, фото или меню бот автоматически удалит их из переписки по истечении выбранного времени."
    )
    kb = settings_kb(sec, user["delete_user_messages"])
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await smart_answer(callback.message, text, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("set_timer:"))
async def cb_set_timer(callback: CallbackQuery):
    seconds = int(callback.data.split(":")[1])
    await db.set_auto_delete_seconds(callback.from_user.id, seconds)
    user = await db.get_user(callback.from_user.id)
    status_str = f"через <b>{seconds} сек.</b>" if seconds > 0 else "<b>ВЫКЛЮЧЕНО</b>"
    text = (
        "⚙️ <b>Настройки автоудаления</b>\n\n"
        f"✅ Новый таймер установлен: {status_str}"
    )
    kb = settings_kb(seconds, user["delete_user_messages"])
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await smart_answer(callback.message, text, reply_markup=kb)
    if seconds > 0:
        schedule_bot_message(callback.bot, callback.message.chat.id, callback.message.message_id, seconds)
    await callback.answer(f"Таймер: {seconds} сек.")


@dp.callback_query(F.data == "toggle_user_msgs")
async def cb_toggle_user_msgs(callback: CallbackQuery):
    new_val = await db.toggle_delete_user_messages(callback.from_user.id)
    user = await db.get_user(callback.from_user.id)
    sec = user["auto_delete_seconds"]
    status_str = f"через <b>{sec} сек.</b>" if sec > 0 else "<b>ВЫКЛЮЧЕНО</b>"
    text = (
        "⚙️ <b>Настройки автоудаления</b>\n\n"
        f"Текущий таймер: {status_str}\n"
        f"Удаление ваших сообщений: <b>{'ВКЛ' if new_val else 'ВЫКЛ'}</b>"
    )
    kb = settings_kb(sec, new_val)
    try:
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await smart_answer(callback.message, text, reply_markup=kb)
    await callback.answer("Настройка обновлена")


@dp.callback_query(F.data == "custom_timer")
async def cb_custom_timer(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BotStates.waiting_custom_seconds)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="settings")]]
    )
    try:
        await callback.message.edit_text(
            "✏️ Введите число секунд (от <b>1</b> до <b>86400</b>), через которое бот будет удалять свои сообщения (или <b>0</b> для отключения):",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        await smart_answer(
            callback.message,
            "✏️ Введите число секунд (от 1 до 86400) или 0 для отключения:",
            reply_markup=kb,
        )
    await callback.answer()


@dp.message(BotStates.waiting_custom_seconds)
async def process_custom_seconds(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await smart_answer(message, "⚠️ Введите целое положительное число секунд (например: <code>15</code>).")
        return

    seconds = int(raw)
    if seconds > 86400:
        await smart_answer(message, "⚠️ Максимальное значение — 86400 секунд (24 часа).")
        return

    await state.clear()
    await db.set_auto_delete_seconds(message.from_user.id, seconds)
    user = await db.get_user(message.from_user.id)
    await smart_answer(
        message,
        f"✅ Таймер автоудаления установлен на <b>{seconds} сек.</b>",
        reply_markup=settings_kb(seconds, user["delete_user_messages"]),
    )


# --- ЗАГРУЗКА ФОТО В БД ---

@dp.message(F.photo)
async def handle_photo_upload(message: Message):
    photo = message.photo[-1]
    file_info = await message.bot.get_file(photo.file_id)
    buf = io.BytesIO()
    await message.bot.download_file(file_info.file_path, destination=buf)
    image_bytes = buf.getvalue()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    file_name = f"photo_{timestamp}.jpg"

    photo_id = await db.save_photo(
        user_id=message.from_user.id,
        file_name=file_name,
        caption=message.caption,
        file_size=len(image_bytes),
        is_document=False,
        image_data=image_bytes,
    )

    await smart_answer(
        message,
        f"✅ <b>Фото сохранено в БД!</b>\n"
        f"🆔 ID: <code>#{photo_id}</code> | 📦 Размер: <b>{format_bytes(len(image_bytes))}</b>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🖼 Открыть галерею", callback_data="gallery:0"),
                    InlineKeyboardButton(text="🗑 Удалить это фото", callback_data=f"del_photo:{photo_id}:0"),
                ]
            ]
        ),
    )


@dp.message(F.document)
async def handle_document_upload(message: Message):
    doc = message.document
    if not doc.mime_type or not doc.mime_type.startswith("image/"):
        await smart_answer(message, "⚠️ Поддерживаются только фотографии и изображения.")
        return

    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await smart_answer(message, "⚠️ Максимальный размер файла для Telegram Bot API — 20 МБ.")
        return

    file_info = await message.bot.get_file(doc.file_id)
    buf = io.BytesIO()
    await message.bot.download_file(file_info.file_path, destination=buf)
    image_bytes = buf.getvalue()

    file_name = doc.file_name or f"image_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"

    photo_id = await db.save_photo(
        user_id=message.from_user.id,
        file_name=file_name,
        caption=message.caption,
        file_size=len(image_bytes),
        is_document=True,
        image_data=image_bytes,
    )

    await smart_answer(
        message,
        f"✅ <b>Оригинал фото сохранён в БД!</b>\n"
        f"🆔 ID: <code>#{photo_id}</code> | 📄 Файл: <code>{file_name}</code> ({format_bytes(len(image_bytes))})",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🖼 Открыть галерею", callback_data="gallery:0"),
                    InlineKeyboardButton(text="🗑 Удалить это фото", callback_data=f"del_photo:{photo_id}:0"),
                ]
            ]
        ),
    )


# --- ПРОСМОТР, СКАЧИВАНИЕ И УДАЛЕНИЕ ИЗ БД ---

@dp.callback_query(F.data.startswith("gallery:"))
async def cb_gallery(callback: CallbackQuery):
    offset = int(callback.data.split(":")[1])
    user_id = callback.from_user.id
    total = await db.count_photos(user_id)

    if total == 0:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu")]]
        )
        try:
            await callback.message.edit_text("📭 В базе данных пока нет сохранённых фото.", reply_markup=kb)
        except Exception:
            await smart_answer(callback.message, "📭 В базе данных пока нет сохранённых фото.", reply_markup=kb)
        await callback.answer()
        return

    if offset >= total:
        offset = max(0, total - 1)

    item = await db.get_photo_by_offset(user_id, offset)
    if not item:
        await callback.answer("Фото не найдено", show_alert=True)
        return

    created_str = item["created_at"].strftime("%d.%m.%Y %H:%M")
    caption_line = f"\n📝 Подпись: <i>{item['caption']}</i>" if item["caption"] else ""
    caption = (
        f"🆔 <b>Фото #{item['id']}</b>\n"
        f"📄 Имя: <code>{item['file_name']}</code>\n"
        f"📦 Размер: <b>{format_bytes(item['file_size'])}</b>\n"
        f"📅 Загружено: {created_str}"
        f"{caption_line}"
    )

    try:
        await callback.message.delete()
    except Exception:
        pass

    input_file = BufferedInputFile(item["image_data"], filename=item["file_name"])
    await smart_send_photo(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        user_id=user_id,
        photo=input_file,
        caption=caption,
        reply_markup=gallery_item_kb(item["id"], offset, total),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("download:"))
async def cb_download_photo(callback: CallbackQuery):
    photo_id = int(callback.data.split(":")[1])
    item = await db.get_photo_by_id(photo_id, callback.from_user.id)
    if not item:
        await callback.answer("❌ Фото не найдено в БД.", show_alert=True)
        return

    doc_file = BufferedInputFile(item["image_data"], filename=item["file_name"])
    await smart_send_document(
        bot=callback.bot,
        chat_id=callback.message.chat.id,
        user_id=callback.from_user.id,
        document=doc_file,
        caption=f"📥 Оригинал фото <b>#{item['id']}</b> (<code>{item['file_name']}</code>)",
    )
    await callback.answer("Файл отправлен!")


@dp.callback_query(F.data.startswith("del_photo:"))
async def cb_delete_photo(callback: CallbackQuery):
    parts = callback.data.split(":")
    photo_id = int(parts[1])
    offset = int(parts[2])
    deleted = await db.delete_photo(photo_id, callback.from_user.id)
    if deleted:
        await callback.answer(f"🗑 Фото #{photo_id} удалено из БД!")
    else:
        await callback.answer("Фото уже удалено.", show_alert=True)

    callback.data = f"gallery:{offset}"
    await cb_gallery(callback)


@dp.callback_query(F.data == "confirm_del_all")
async def cb_confirm_del_all(callback: CallbackQuery):
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔥 ДА, УДАЛИТЬ ВСЁ", callback_data="execute_del_all"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="gallery:0"),
            ]
        ]
    )
    try:
        await callback.message.delete()
    except Exception:
        pass
    await smart_answer(
        callback.message,
        "⚠️ <b>Вы уверены, что хотите безвозвратно удалить ВСЕ фотографии из базы данных?</b>",
        reply_markup=kb,
    )
    await callback.answer()


@dp.callback_query(F.data == "execute_del_all")
async def cb_execute_del_all(callback: CallbackQuery):
    count = await db.delete_all_photos(callback.from_user.id)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await smart_answer(
        callback.message,
        f"🗑 База очищена. Удалено фотографий: <b>{count}</b>.",
        reply_markup=main_menu_kb(),
    )
    await callback.answer("Все фото удалены")


# --- ЗАПАСНОЙ ОБРАБОТЧИК ДЛЯ ЛЮБОГО ТЕКСТА ПОСЛЕ ВХОДА ---

@dp.message()
async def handle_fallback_text(message: Message):
    await smart_answer(
        message,
        "🗄 <b>Вы уже авторизованы!</b>\n\n"
        "Просто отправь мне любое <b>фото</b> (или фото файлом), чтобы сохранить его в базу.",
        reply_markup=main_menu_kb(),
    )


# --- ЗАПУСК ---

async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Переменная окружения BOT_TOKEN не задана!")
    if not ALLOWED_IDS:
        logger.warning("ALLOWED_IDS пуст! Бот будет доступен любому, кто знает пароль.")
    else:
        logger.info(f"Разрешённые Telegram ID: {ALLOWED_IDS}")

    await db.init_db()
    logger.info("Подключение к PostgreSQL установлено, таблицы проверены.")

    bot = Bot(token=BOT_TOKEN)
    try:
        await dp.start_polling(bot)
    finally:
        await db.close_db()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
