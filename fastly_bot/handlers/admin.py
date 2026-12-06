from __future__ import annotations

from contextlib import suppress

from aiogram import F, Router
from aiogram.filters import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..config import Config
from ..db import DB
from ..ui import CANCEL, MENU, AdminAdd, esc, kb, note_ok, row, show, title

router = Router(name="admin")


class IsAdmin(Filter):
    async def __call__(self, event, is_admin: bool = False) -> bool:
        return is_admin


router.message.filter(IsAdmin())
router.callback_query.filter(IsAdmin())


def who(r) -> str:
    name = r["name"] or f"ID {r['tg_id']}"
    return name + (f" · @{r['username']}" if r["username"] else "")


async def admin_view(db: DB, cfg: Config, note: str = ""):
    users = [u for u in await db.list_users() if u["tg_id"] not in cfg.admin_ids]
    reqs = await db.list_requests()
    lines = [title("Администрирование"), "",
             row("Пользователи", len(users)),
             row("Заявки", len(reqs))]
    rows = []
    if reqs:
        lines += ["", "<b>Заявки</b> <i>— ✓ выдать доступ, ✕ отклонить</i>"]
        for r in reqs:
            rows.append([(f"✓  {who(r)}"[:50], f"adm:ok:{r['tg_id']}"), ("✕", f"adm:no:{r['tg_id']}")])
    for u in users:
        rows.append([(f"👤  {who(u)}"[:50], f"adm:u:{u['tg_id']}")])
    rows.append([("＋ Выдать доступ по ID", "adm:add")])
    rows.append(MENU)
    if not users and not reqs:
        lines += ["", "<i>Доступ есть только у вас. Пользователь может отправить заявку через /start "
                  "или вы можете выдать доступ по его Telegram ID.</i>"]
    return (note_ok(note) if note else "") + "\n".join(lines), kb(*rows)


@router.callback_query(F.data == "adm")
async def cb_admin(cb: CallbackQuery, db: DB, cfg: Config):
    await show(cb, *await admin_view(db, cfg))


async def _notify(bot, uid: int, text: str, markup=None):
    with suppress(Exception):
        await bot.send_message(uid, text, reply_markup=markup)


@router.callback_query(F.data.startswith("adm:ok:"))
async def cb_approve(cb: CallbackQuery, db: DB, cfg: Config):
    parts = cb.data.split(":")
    uid = int(parts[2])
    req = await db.pop_request(uid)
    await db.add_user(uid, req["name"] if req else None, req["username"] if req else None)
    await _notify(cb.bot, uid, title("Доступ открыт") + "\n\nАдминистратор выдал вам доступ к боту.",
                  kb([("Открыть меню →", "m")]))
    label = who(req) if req else str(uid)
    if len(parts) > 3:  # кнопка из уведомления — правим само уведомление
        with suppress(Exception):
            await cb.message.edit_text(f"✓ Доступ выдан: {esc(label)}")
        return await cb.answer()
    await show(cb, *await admin_view(db, cfg, f"Доступ выдан: {label}"))


@router.callback_query(F.data.startswith("adm:no:"))
async def cb_deny(cb: CallbackQuery, db: DB, cfg: Config):
    parts = cb.data.split(":")
    req = await db.pop_request(int(parts[2]))
    label = who(req) if req else parts[2]
    if len(parts) > 3:
        with suppress(Exception):
            await cb.message.edit_text(f"✕ Заявка отклонена: {esc(label)}")
        return await cb.answer()
    await show(cb, *await admin_view(db, cfg, f"Заявка отклонена: {label}"))


@router.callback_query(F.data.startswith("adm:u:"))
async def cb_user(cb: CallbackQuery, db: DB):
    uid = int(cb.data.split(":")[2])
    u = await db.get_user(uid)
    if not u:
        return await cb.answer("Пользователь не найден")
    n = await db.count_accounts(uid)
    text = (title(u["name"] or "Пользователь") + "\n\n"
            + (row("Username", "@" + esc(u["username"])) + "\n" if u["username"] else "")
            + row("ID", f"<code>{uid}</code>") + "\n"
            + row("Аккаунтов Fastly", n))
    await show(cb, text, kb([("✕ Забрать доступ", f"adm:rm:{uid}")], [("← Назад", "adm")]))


@router.callback_query(F.data.startswith("adm:rm:"))
async def cb_remove_ask(cb: CallbackQuery):
    uid = cb.data.split(":")[2]
    await show(cb, title("Забрать доступ?") + "\n\nПодключённые пользователем аккаунты Fastly "
               "будут удалены из бота (в самом Fastly ничего не изменится).",
               kb([("✕ Забрать", f"adm:rmok:{uid}"), ("Отмена", f"adm:u:{uid}")]))


@router.callback_query(F.data.startswith("adm:rmok:"))
async def cb_remove(cb: CallbackQuery, db: DB, cfg: Config):
    uid = int(cb.data.split(":")[2])
    await db.remove_user(uid)
    await _notify(cb.bot, uid, "🔒 Доступ к боту закрыт администратором.")
    await show(cb, *await admin_view(db, cfg, "Доступ закрыт"))


@router.callback_query(F.data == "adm:add")
async def cb_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminAdd.uid)
    await show(cb, title("Выдать доступ") + "\n\n"
               "Отправьте Telegram ID пользователя или перешлите сюда любое его сообщение.\n"
               "<i>Свой ID человек увидит, открыв бота.</i>", kb(CANCEL("adm")))


@router.message(AdminAdd.uid)
async def msg_add(message: Message, db: DB, cfg: Config, state: FSMContext):
    uid, name, username = None, None, None
    origin = message.forward_origin
    if origin is not None and getattr(origin, "sender_user", None):
        u = origin.sender_user
        uid, name, username = u.id, u.full_name, u.username
    elif message.text and message.text.strip().lstrip("-").isdigit():
        uid = int(message.text.strip())
    if not uid:
        return await show(message, title("Выдать доступ") + "\n\n✕ Не удалось определить ID. "
                          "Отправьте число или перешлите сообщение (если у человека скрыт профиль "
                          "при пересылке — только число).", kb(CANCEL("adm")))
    await state.clear()
    req = await db.pop_request(uid)
    if req and not name:
        name, username = req["name"], req["username"]
    await db.add_user(uid, name, username)
    await _notify(message.bot, uid, title("Доступ открыт") + "\n\nАдминистратор выдал вам доступ к боту.",
                  kb([("Открыть меню →", "m")]))
    await show(message, *await admin_view(db, cfg, f"Доступ выдан: {name or uid}"))
