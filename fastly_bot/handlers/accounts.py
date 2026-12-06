from __future__ import annotations

import re
from contextlib import suppress

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..db import DB
from ..fastly import Fastly, FastlyError, create_token
from ..ui import CANCEL, MENU, AddToken, Login, esc, kb, note_ok, show, title

router = Router(name="accounts")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


async def accounts_view(db: DB, uid: int, note: str = ""):
    accs = await db.accounts(uid)
    active = await db.active_account(uid)
    lines = [title("Аккаунты", str(len(accs)) if accs else None), ""]
    if not accs:
        lines.append("Пока пусто. Подключите аккаунт Fastly.")
    rows = []
    for a in accs:
        mark = "●" if active and a.id == active.id else "○"
        rows.append([(f"{mark}  {a.label}", f"acc:sel:{a.id}"), ("✕", f"acc:del:{a.id}")])
    if accs:
        lines.append("<i>● текущий · нажмите на аккаунт, чтобы переключиться</i>")
    rows.append([("＋ Добавить аккаунт", "acc:add")])
    rows.append(MENU)
    return (note_ok(note) if note else "") + "\n".join(lines), kb(*rows)


@router.callback_query(F.data == "acc")
async def cb_accounts(cb: CallbackQuery, db: DB):
    await show(cb, *await accounts_view(db, cb.from_user.id))


@router.callback_query(F.data.startswith("acc:sel:"))
async def cb_select(cb: CallbackQuery, db: DB):
    acc = await db.account(cb.from_user.id, int(cb.data.split(":")[2]))
    if acc:
        await db.set_active(cb.from_user.id, acc.id)
        with suppress(Exception):
            await cb.answer(f"Текущий: {acc.label}")
    await show(cb, *await accounts_view(db, cb.from_user.id))


@router.callback_query(F.data.startswith("acc:del:"))
async def cb_delete(cb: CallbackQuery, db: DB):
    acc = await db.account(cb.from_user.id, int(cb.data.split(":")[2]))
    if not acc:
        return await show(cb, *await accounts_view(db, cb.from_user.id))
    extra = "\nAPI-токен, который бот выпустил при входе, будет отозван." if acc.kind == "login" else ""
    await show(cb, title("Удалить аккаунт?") + f"\n\n<b>{esc(acc.label)}</b>\n{esc(acc.email)}{extra}\n\n"
               "<i>Сервисы в Fastly не затрагиваются.</i>",
               kb([("✕ Удалить", f"acc:rm:{acc.id}"), ("Отмена", "acc")]))


@router.callback_query(F.data.startswith("acc:rm:"))
async def cb_remove(cb: CallbackQuery, db: DB):
    acc = await db.account(cb.from_user.id, int(cb.data.split(":")[2]))
    if acc:
        if acc.kind == "login":
            with suppress(FastlyError):
                await Fastly(acc.token).revoke_self()
        await db.delete_account(cb.from_user.id, acc.id)
    await show(cb, *await accounts_view(db, cb.from_user.id, "Аккаунт удалён" if acc else ""))


# ---------- добавление ----------
@router.callback_query(F.data == "acc:add")
async def cb_add(cb: CallbackQuery):
    await show(cb, title("Подключить аккаунт") + "\n\n"
               "<b>Email и пароль</b> — бот сам выпустит API-токен. Пароль не сохраняется, "
               "а ваше сообщение с ним сразу удаляется.\n\n"
               "<b>API-токен</b> — если вы входите в Fastly через Google/SSO "
               "(у таких аккаунтов нет пароля) или включён вход только по SSO.",
               kb([("✉ Email и пароль", "acc:login")], [("⌘ API-токен", "acc:token")], [("← Назад", "acc")]))


async def _save(event, db: DB, state: FSMContext, token: str, kind: str, email_hint: str = ""):
    api = Fastly(token)
    user = await api.current_user()
    label = ""
    with suppress(FastlyError):
        cust = await api.current_customer()
        label = cust.get("name") or ""
    email = user.get("login") or email_hint
    label = label or user.get("name") or email or "Fastly"
    await db.add_account(event.from_user.id, label, email, token, kind)
    await state.clear()
    await show(event, *await accounts_view(db, event.from_user.id, f"Подключён: {label}"))


# --- API-токен ---
@router.callback_query(F.data == "acc:token")
async def cb_token(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AddToken.token)
    await show(cb, title("API-токен") + "\n\n"
               "Fastly → <b>Account</b> → <b>API tokens</b> → <b>Create token</b>\n"
               "Scope: <b>Global API access</b>, Services: <b>All services</b>.\n\n"
               "Отправьте токен сообщением — бот сразу его удалит из чата.",
               kb([("Открыть Fastly", "url:https://manage.fastly.com/account/personal/tokens")], CANCEL("acc")))


@router.message(AddToken.token, F.text)
async def msg_token(message: Message, db: DB, state: FSMContext):
    token = message.text.strip()
    try:
        await _save(message, db, state, token, "token")
    except FastlyError as e:
        await show(message, title("API-токен") + f"\n\n✕ Не подошёл: <code>{esc(e.msg)}</code>\n\n"
                   "Отправьте другой токен.", kb(CANCEL("acc")))


# --- email + пароль ---
@router.callback_query(F.data == "acc:login")
async def cb_login(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Login.email)
    await show(cb, title("Вход в Fastly", "1 из 2") + "\n\nEmail аккаунта Fastly:", kb(CANCEL("acc")))


@router.message(Login.email, F.text)
async def msg_email(message: Message, state: FSMContext):
    email = message.text.strip()
    if not EMAIL_RE.match(email):
        return await show(message, title("Вход в Fastly", "1 из 2") + "\n\n✕ Это не похоже на email. "
                          "Попробуйте ещё раз:", kb(CANCEL("acc")))
    await state.update_data(email=email)
    await state.set_state(Login.password)
    await show(message, title("Вход в Fastly", "2 из 2") + f"\n\n{esc(email)}\n\nПароль:\n"
               "<i>Сообщение будет удалено сразу после отправки.</i>", kb(CANCEL("acc")))


async def _try_login(message: Message, db: DB, state: FSMContext, otp: str = None):
    data = await state.get_data()
    email, password = data.get("email"), data.get("password")
    try:
        res = await create_token(email, password, otp)
    except FastlyError as e:
        if e.needs_otp:
            await state.set_state(Login.otp)
            return await show(message, title("Двухфакторная защита") + "\n\n"
                              "Введите 6-значный код из приложения-аутентификатора:", kb(CANCEL("acc")))
        await state.set_data({"email": email})
        await state.set_state(Login.password)
        return await show(message, title("Вход в Fastly", "2 из 2") + f"\n\n✕ <code>{esc(e.msg)}</code>\n\n"
                          "Введите пароль ещё раз или используйте API-токен.",
                          kb([("⌘ Войти по API-токену", "acc:token")], CANCEL("acc")))
    token = (res or {}).get("access_token")
    if not token:
        return await show(message, title("Вход в Fastly") + "\n\n✕ Fastly не вернул токен.", kb(CANCEL("acc")))
    await _save(message, db, state, token, "login", email)


@router.message(Login.password, F.text)
async def msg_password(message: Message, db: DB, state: FSMContext):
    await state.update_data(password=message.text)
    await _try_login(message, db, state)


@router.message(Login.otp, F.text)
async def msg_otp(message: Message, db: DB, state: FSMContext):
    await _try_login(message, db, state, otp=message.text.strip().replace(" ", ""))
