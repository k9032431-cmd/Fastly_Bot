from __future__ import annotations

import logging
from contextlib import suppress

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart, ExceptionTypeFilter
from aiogram.types import CallbackQuery, ErrorEvent, Message

from ..config import Config
from ..db import DB
from ..fastly import FastlyError
from ..ui import MENU, esc, fresh, kb, row, show, title

log = logging.getLogger(__name__)
router = Router(name="common")

# callback-и, которые работают внутри пошагового ввода и не должны его сбрасывать
WIZARD_PREFIX = "w:"


class Access(BaseMiddleware):
    """Пускает только админа и пользователей, которым админ выдал доступ."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if user is None or (chat is not None and chat.type != "private"):
            return None

        cfg: Config = data["cfg"]
        db: DB = data["db"]
        is_admin = user.id in cfg.admin_ids
        data["is_admin"] = is_admin

        if is_admin or await db.is_user(user.id):
            if isinstance(event, CallbackQuery) and not (event.data or "").startswith(WIZARD_PREFIX):
                state = data.get("state")
                if state is not None and await state.get_state() is not None:
                    await state.clear()
            return await handler(event, data)

        if isinstance(event, CallbackQuery) and event.data == "req":
            return await handler(event, data)

        text = (title("Fastly CDN") + "\n\n"
                "🔒 Бот приватный — доступ выдаёт администратор.\n\n"
                + row("Ваш ID", f"<code>{user.id}</code>"))
        await show(event, text, kb([("Запросить доступ", "req")]))
        return None


# ---------- главное меню ----------
async def menu_view(db: DB, uid: int, is_admin: bool):
    acc = await db.active_account(uid)
    n = await db.count_accounts(uid)
    lines = [title("Fastly CDN"), ""]
    if acc:
        lines.append(row("Аккаунт", f"<b>{esc(acc.label)}</b>"))
        if acc.email:
            lines.append(row("Логин", esc(acc.email)))
        if n > 1:
            lines.append(row("Всего аккаунтов", n))
    else:
        lines.append("Аккаунт не подключён.\nДобавьте его, чтобы управлять CDN.")

    rows = []
    if acc:
        rows.append([("☰ Сервисы", "svc"), ("＋ Новый CDN", "new")])
        rows.append([("⇄ Аккаунты", "acc")])
    else:
        rows.append([("＋ Подключить аккаунт", "acc:add")])
    if is_admin:
        rows.append([("⚙ Администрирование", "adm")])
    return "\n".join(lines), kb(*rows)


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(message: Message, db: DB, is_admin: bool, state):
    await state.clear()
    u = message.from_user
    if is_admin:
        await db.add_user(u.id, u.full_name, u.username)
    text, markup = await menu_view(db, u.id, is_admin)
    await fresh(message, text, markup)


@router.callback_query(F.data == "m")
async def cb_menu(cb: CallbackQuery, db: DB, is_admin: bool):
    text, markup = await menu_view(db, cb.from_user.id, is_admin)
    await show(cb, text, markup)


# ---------- заявка на доступ ----------
@router.callback_query(F.data == "req")
async def cb_request(cb: CallbackQuery, db: DB, cfg: Config):
    u = cb.from_user
    created = await db.add_request(u.id, u.full_name, u.username)
    if created:
        who = esc(u.full_name) + (f" · @{esc(u.username)}" if u.username else "")
        for admin in cfg.admin_ids:
            with suppress(Exception):
                await cb.bot.send_message(
                    admin,
                    title("Заявка на доступ") + f"\n\n{who}\n" + row("ID", f"<code>{u.id}</code>"),
                    reply_markup=kb([("✓ Выдать", f"adm:ok:{u.id}:n"), ("✕ Отклонить", f"adm:no:{u.id}:n")]),
                )
    await show(cb, title("Заявка отправлена") + "\n\n"
               "Как только администратор одобрит её, придёт уведомление.")


# ---------- ошибки ----------
def _error_target(update):
    if update.callback_query:
        return update.callback_query
    if update.message:
        return update.message
    return None


def _back_for(cb_data: str):
    parts = (cb_data or "").split(":")
    if len(parts) >= 2 and len(parts[1]) >= 16:  # похоже на service id
        return [("← К сервису", f"s:{parts[1]}"), MENU[0]]
    return MENU


@router.errors(ExceptionTypeFilter(FastlyError))
async def on_fastly_error(event: ErrorEvent):
    e: FastlyError = event.exception
    target = _error_target(event.update)
    if target is None:
        return
    hint = ""
    if e.status in (401, 403):
        hint = "\n\n<i>Токен недействителен или у него нет прав. Нужен токен со scope «Global».</i>"
    elif e.status == 0:
        hint = "\n\n<i>Проверьте соединение сервера с интернетом.</i>"
    text = title("Ошибка Fastly", str(e.status) if e.status else None) + f"\n\n<code>{esc(e.msg)}</code>{hint}"
    data = target.data if isinstance(target, CallbackQuery) else ""
    await show(target, text, kb(_back_for(data)))


@router.errors()
async def on_error(event: ErrorEvent):
    log.exception("Unhandled error", exc_info=event.exception)
    target = _error_target(event.update)
    if target is not None:
        with suppress(Exception):
            await show(target, title("Что-то пошло не так") + f"\n\n<code>{esc(event.exception)}</code>", kb(MENU))


# ---------- «мусор» ----------
async def stray_message(message: Message):
    with suppress(TelegramBadRequest):
        await message.delete()


async def stray_callback(cb: CallbackQuery):
    with suppress(TelegramBadRequest):
        await cb.answer("Кнопка устарела — откройте меню заново", show_alert=False)


fallback = Router(name="fallback")
fallback.message.register(stray_message)
fallback.callback_query.register(stray_callback)
