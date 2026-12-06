"""Единый «экран»: бот держит в чате одно сообщение и перерисовывает его,
а сообщения пользователя (в т.ч. пароли и токены) сразу удаляет."""
from __future__ import annotations

import html
from contextlib import suppress
from typing import Optional, Union

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .db import DB
from .fastly import Fastly

SCREENS: dict = {}  # chat_id -> message_id текущего экрана

DEFAULT_VCL = "h3.alt_svc();\nreturn(pass);"
FASTLY_SUFFIX = ".global.ssl.fastly.net"

Event = Union[Message, CallbackQuery]


# ---------- FSM ----------
class Create(StatesGroup):
    name = State()
    domain = State()
    host = State()
    confirm = State()


class AddToken(StatesGroup):
    token = State()


class Login(StatesGroup):
    email = State()
    password = State()
    otp = State()


class Port(StatesGroup):
    value = State()


class Snip(StatesGroup):
    name = State()
    type = State()
    code = State()


class AdminAdd(StatesGroup):
    uid = State()


# ---------- форматирование ----------
def esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


def title(text: str, sub: str = None) -> str:
    head = f"<b>{esc(text)}</b>"
    if sub:
        head += f"  <i>· {esc(sub)}</i>"
    return head


def row(label: str, value) -> str:
    return f"<i>{esc(label)}</i>   {value}"


def note_ok(text: str) -> str:
    return f"✓ <i>{esc(text)}</i>\n\n"


# ---------- клавиатуры ----------
def kb(*rows) -> InlineKeyboardMarkup:
    """kb([("Текст", "data"), ...], ...). data вида "url:https://..." — ссылка."""
    out = []
    for r in rows:
        if not r:
            continue
        line = []
        for text, data in r:
            if data.startswith("url:"):
                line.append(InlineKeyboardButton(text=text, url=data[4:]))
            else:
                line.append(InlineKeyboardButton(text=text, callback_data=data))
        out.append(line)
    return InlineKeyboardMarkup(inline_keyboard=out)


def back(data: str, text: str = "← Назад"):
    return [(text, data)]


MENU = [("☰ Меню", "m")]
CANCEL = lambda to="m": [("✕ Отмена", to)]  # noqa: E731


# ---------- отрисовка ----------
async def show(event: Event, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    if isinstance(event, CallbackQuery):
        bot = event.bot
        msg = event.message
        chat_id = msg.chat.id
        if isinstance(msg, Message):
            SCREENS[chat_id] = msg.message_id
        with suppress(TelegramBadRequest):
            await event.answer()
    else:
        bot = event.bot
        chat_id = event.chat.id
        with suppress(TelegramBadRequest):
            await event.delete()

    mid = SCREENS.get(chat_id)
    if mid:
        try:
            await bot.edit_message_text(text=text, chat_id=chat_id, message_id=mid, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
    m = await bot.send_message(chat_id, text, reply_markup=markup)
    SCREENS[chat_id] = m.message_id


async def fresh(message: Message, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    """Новый экран внизу чата (для /start): старый удаляем."""
    chat_id = message.chat.id
    old = SCREENS.pop(chat_id, None)
    with suppress(TelegramBadRequest):
        await message.delete()
    if old:
        with suppress(TelegramBadRequest):
            await message.bot.delete_message(chat_id, old)
    m = await message.bot.send_message(chat_id, text, reply_markup=markup)
    SCREENS[chat_id] = m.message_id


async def need_api(event: Event, db: DB) -> Optional[Fastly]:
    acc = await db.active_account(event.from_user.id)
    if acc:
        return Fastly(acc.token)
    await show(event, title("Нет аккаунта") + "\n\nСначала подключите аккаунт Fastly.",
               kb([("＋ Подключить аккаунт", "acc:add")], MENU))
    return None
