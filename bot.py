import asyncio
import html
import logging
import os
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ContentType, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
)
from dotenv import load_dotenv

from db import DB

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPPORT_CHAT_ID = int(os.getenv("SUPPORT_CHAT_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "support.db")
# Префикс для внутренних заметок в топике: такие сообщения клиенту не уходят
NOTE_PREFIX = os.getenv("NOTE_PREFIX", "!")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("support")

db = DB(DB_PATH)
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
user_router = Router()
group_router = Router()

# Типы сообщений, которые пересылаем (служебные — нет)
CONTENT = {
    ContentType.TEXT, ContentType.PHOTO, ContentType.VIDEO, ContentType.DOCUMENT,
    ContentType.AUDIO, ContentType.VOICE, ContentType.VIDEO_NOTE, ContentType.STICKER,
    ContentType.ANIMATION, ContentType.LOCATION, ContentType.CONTACT,
}

STATUS = {
    "open": ("🟢", "Новый"),
    "in_work": ("🟡", "В работе"),
    "closed": ("✅", "Закрыт"),
}


# ---------- оформление ----------

def topic_name(t) -> str:
    icon, _ = STATUS[t["status"]]
    return f"{icon} #{t['id']} · {t['user_name']}"[:128]


def card_text(t) -> str:
    icon, label = STATUS[t["status"]]
    created = datetime.fromtimestamp(t["created_at"]).strftime("%d.%m.%Y %H:%M")
    lines = [
        f"<b>Тикет #{t['id']}</b>",
        f"Статус: {icon} {label}",
        f"Клиент: <a href=\"tg://user?id={t['user_id']}\">{html.escape(t['user_name'])}</a>"
        f" (<code>{t['user_id']}</code>)",
        f"Создан: {created}",
    ]
    if t["assignee"]:
        lines.append(f"Исполнитель: {html.escape(t['assignee'])}")
    if t["closed_at"]:
        lines.append(f"Закрыт: {datetime.fromtimestamp(t['closed_at']).strftime('%d.%m.%Y %H:%M')}")
    if t["rating"]:
        lines.append(f"Оценка: {'⭐' * t['rating']}")
    lines.append(
        f"\n<i>Отвечайте в этом топике — бот перешлёт ответ клиенту. "
        f"Сообщения, начинающиеся с «{html.escape(NOTE_PREFIX)}», — внутренние заметки.</i>"
    )
    return "\n".join(lines)


def card_kb(t) -> InlineKeyboardMarkup:
    tid = t["id"]
    if t["status"] == "closed":
        rows = [[InlineKeyboardButton(text="🔄 Переоткрыть", callback_data=f"t:reopen:{tid}")]]
    else:
        rows = [[
            InlineKeyboardButton(text="🙋 Взять в работу", callback_data=f"t:take:{tid}"),
            InlineKeyboardButton(text="✅ Закрыть", callback_data=f"t:close:{tid}"),
        ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rating_kb(tid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{i}⭐", callback_data=f"rate:{tid}:{i}") for i in range(1, 6)
    ]])


def display_name(user) -> str:
    name = user.full_name or "Без имени"
    if user.username:
        name += f" @{user.username}"
    return name


# ---------- операции с тикетами ----------

async def refresh(ticket_id: int):
    """Обновить карточку и название топика под текущее состояние тикета."""
    t = await db.get(ticket_id)
    if not t or not t["thread_id"]:
        return t
    try:
        await bot.edit_forum_topic(SUPPORT_CHAT_ID, t["thread_id"], name=topic_name(t))
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            log.warning("edit topic: %s", e)
    if t["card_msg_id"]:
        try:
            await bot.edit_message_text(
                card_text(t), chat_id=SUPPORT_CHAT_ID, message_id=t["card_msg_id"],
                reply_markup=card_kb(t),
            )
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                log.warning("edit card: %s", e)
    return t


async def open_topic(ticket_id: int):
    """Создать топик и карточку для тикета."""
    t = await db.get(ticket_id)
    topic = await bot.create_forum_topic(SUPPORT_CHAT_ID, name=topic_name(t))
    card = await bot.send_message(
        SUPPORT_CHAT_ID, card_text(t), message_thread_id=topic.message_thread_id,
        reply_markup=card_kb(t),
    )
    try:
        await bot.pin_chat_message(SUPPORT_CHAT_ID, card.message_id, disable_notification=True)
    except TelegramBadRequest:
        pass
    await db.update(ticket_id, thread_id=topic.message_thread_id, card_msg_id=card.message_id)
    return await db.get(ticket_id)


async def close_ticket(t, by: str):
    if t["status"] == "closed":
        return
    await db.update(t["id"], status="closed", closed_at=int(time.time()))
    t = await refresh(t["id"])
    await bot.send_message(SUPPORT_CHAT_ID, f"🔒 Тикет закрыт ({html.escape(by)})",
                           message_thread_id=t["thread_id"])
    try:
        await bot.close_forum_topic(SUPPORT_CHAT_ID, t["thread_id"])
    except TelegramBadRequest as e:
        log.warning("close topic: %s", e)
    try:
        await bot.send_message(
            t["user_id"],
            f"✅ Обращение #{t['id']} закрыто. Если вопрос остался — просто напишите, "
            f"и мы создадим новое.\n\nОцените, пожалуйста, работу поддержки:",
            reply_markup=rating_kb(t["id"]),
        )
    except TelegramForbiddenError:
        pass


# ---------- сторона клиента (личка) ----------

@user_router.message(CommandStart())
async def user_start(m: Message):
    await m.answer(
        "👋 Здравствуйте! Это служба поддержки.\n\n"
        "Опишите вашу проблему одним или несколькими сообщениями — можно прикладывать "
        "скриншоты, файлы и голосовые. Мы ответим здесь же.\n\n"
        "/close — закрыть текущее обращение"
    )


@user_router.message(Command("close"))
async def user_close(m: Message):
    t = await db.get_active_ticket(m.from_user.id)
    if not t:
        await m.answer("У вас нет открытых обращений.")
        return
    await close_ticket(t, by="клиентом")


@user_router.message(F.content_type.in_(CONTENT))
async def user_message(m: Message):
    if await db.is_banned(m.from_user.id):
        return
    t = await db.get_active_ticket(m.from_user.id)
    is_new = t is None
    if is_new:
        tid = await db.create_ticket(m.from_user.id, display_name(m.from_user))
        try:
            t = await open_topic(tid)
        except TelegramBadRequest as e:
            log.error("Не удалось создать топик: %s", e)
            await db.delete(tid)
            await m.answer("⚠️ Поддержка временно недоступна, попробуйте позже.")
            return

    try:
        await m.copy_to(SUPPORT_CHAT_ID, message_thread_id=t["thread_id"])
    except TelegramBadRequest as e:
        # Топик удалили вручную — создаём новый для того же тикета
        if "thread not found" in str(e).lower():
            t = await open_topic(t["id"])
            await m.copy_to(SUPPORT_CHAT_ID, message_thread_id=t["thread_id"])
        else:
            raise

    if is_new:
        await m.answer(f"📨 Обращение #{t['id']} создано. Оператор скоро ответит.")
    else:
        try:
            await m.react([ReactionTypeEmoji(emoji="👀")])
        except TelegramBadRequest:
            pass


@user_router.callback_query(F.data.startswith("rate:"))
async def user_rate(c: CallbackQuery):
    _, tid, val = c.data.split(":")
    t = await db.get(int(tid))
    if not t or t["user_id"] != c.from_user.id:
        await c.answer()
        return
    await db.update(t["id"], rating=int(val))
    await refresh(t["id"])
    await c.message.edit_text(f"Спасибо за оценку {'⭐' * int(val)}!")
    await c.answer()


# ---------- сторона поддержки (группа) ----------

@group_router.message(Command("stats"))
async def g_stats(m: Message):
    by_status, avg, n = await db.stats()
    text = (
        "<b>Статистика</b>\n"
        f"🟢 Новые: {by_status.get('open', 0)}\n"
        f"🟡 В работе: {by_status.get('in_work', 0)}\n"
        f"✅ Закрытые: {by_status.get('closed', 0)}"
    )
    if avg:
        text += f"\n⭐ Средняя оценка: {avg:.2f} ({n} оценок)"
    await m.reply(text)


async def ticket_from_topic(m: Message):
    if not m.message_thread_id:
        return None
    return await db.get_by_thread(m.message_thread_id)


@group_router.message(Command("close"))
async def g_close(m: Message):
    t = await ticket_from_topic(m)
    if not t:
        return await m.reply("Команда работает внутри топика тикета.")
    await close_ticket(t, by=m.from_user.full_name)


@group_router.message(Command("take"))
async def g_take(m: Message):
    t = await ticket_from_topic(m)
    if not t or t["status"] == "closed":
        return await m.reply("Нет активного тикета в этом топике.")
    await db.update(t["id"], status="in_work", assignee=m.from_user.full_name)
    await refresh(t["id"])
    await m.reply(f"🙋 {html.escape(m.from_user.full_name)} взял(а) тикет в работу")


@group_router.message(Command("ban", "unban"))
async def g_ban(m: Message):
    t = await ticket_from_topic(m)
    if not t:
        return await m.reply("Команда работает внутри топика тикета.")
    ban = m.text.split()[0].lstrip("/").split("@")[0] == "ban"
    await db.set_banned(t["user_id"], ban)
    await m.reply("🚫 Клиент заблокирован" if ban else "✅ Клиент разблокирован")
    if ban:
        await close_ticket(t, by=m.from_user.full_name)


@group_router.message(F.message_thread_id, F.content_type.in_(CONTENT))
async def g_reply(m: Message):
    if m.from_user.is_bot:
        return
    if m.text and (m.text.startswith(NOTE_PREFIX) or m.text.startswith("/")):
        return  # внутренняя заметка или неизвестная команда
    if m.caption and m.caption.startswith(NOTE_PREFIX):
        return
    t = await ticket_from_topic(m)
    if not t:
        return
    if t["status"] == "closed":
        return await m.reply("⚠️ Тикет закрыт, сообщение не отправлено. Нажмите «Переоткрыть» в карточке.")

    try:
        await m.copy_to(t["user_id"])
    except TelegramForbiddenError:
        return await m.reply("⚠️ Клиент заблокировал бота — сообщение не доставлено.")

    # Первый ответ автоматически переводит тикет в работу
    if t["status"] == "open":
        await db.update(t["id"], status="in_work", assignee=t["assignee"] or m.from_user.full_name)
        await refresh(t["id"])
    try:
        await m.react([ReactionTypeEmoji(emoji="👍")])
    except TelegramBadRequest:
        pass


@group_router.callback_query(F.data.startswith("t:"))
async def g_buttons(c: CallbackQuery):
    _, action, tid = c.data.split(":")
    t = await db.get(int(tid))
    if not t:
        return await c.answer("Тикет не найден", show_alert=True)

    if action == "take":
        if t["status"] == "closed":
            return await c.answer("Тикет уже закрыт")
        await db.update(t["id"], status="in_work", assignee=c.from_user.full_name)
        await refresh(t["id"])
        await c.answer("Тикет ваш 👍")

    elif action == "close":
        await close_ticket(t, by=c.from_user.full_name)
        await c.answer("Закрыто")

    elif action == "reopen":
        if t["status"] != "closed":
            return await c.answer("Тикет и так открыт")
        if await db.get_active_ticket(t["user_id"]):
            return await c.answer("У клиента уже есть другой открытый тикет", show_alert=True)
        await db.update(t["id"], status="in_work", closed_at=None,
                        assignee=t["assignee"] or c.from_user.full_name)
        try:
            await bot.reopen_forum_topic(SUPPORT_CHAT_ID, t["thread_id"])
        except TelegramBadRequest as e:
            log.warning("reopen topic: %s", e)
        await refresh(t["id"])
        await bot.send_message(SUPPORT_CHAT_ID, f"🔄 Тикет переоткрыт ({html.escape(c.from_user.full_name)})",
                               message_thread_id=t["thread_id"])
        try:
            await bot.send_message(t["user_id"], f"🔄 Обращение #{t['id']} снова открыто.")
        except TelegramForbiddenError:
            pass
        await c.answer("Переоткрыто")


# ---------- служебное ----------

@dp.message(Command("chatid"))
async def chat_id(m: Message):
    await m.reply(f"ID этого чата: <code>{m.chat.id}</code>")


async def main():
    if not SUPPORT_CHAT_ID:
        log.warning("SUPPORT_CHAT_ID не задан. Добавьте бота в группу, напишите /chatid "
                    "и пропишите значение в .env")
    user_router.message.filter(F.chat.type == "private")
    group_router.message.filter(F.chat.id == SUPPORT_CHAT_ID)
    group_router.callback_query.filter(F.message.chat.id == SUPPORT_CHAT_ID)
    dp.include_routers(user_router, group_router)

    await db.connect()
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
