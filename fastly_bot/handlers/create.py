from __future__ import annotations

import re
from contextlib import suppress
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..db import DB
from ..fastly import FastlyError
from ..ui import CANCEL, FASTLY_SUFFIX, Create, esc, kb, need_api, row, show, title

router = Router(name="create")

DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$")
HOST_RE = re.compile(r"^[a-z0-9.\-]+$|^\[?[0-9a-f:]+\]?$")


def slug(text: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "-", text.lower())).strip("-")[:63]


def normalize_domain(text: str) -> str:
    d = text.strip().lower()
    if "://" in d:
        d = urlsplit(d).hostname or ""
    d = d.split("/")[0].rstrip(".")
    if d and "." not in d:
        d += FASTLY_SUFFIX
    return d


def parse_host(text: str):
    t = text.strip()
    if "://" not in t:
        t = "//" + t
    u = urlsplit(t)
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        return None, None
    if port is None:
        port = 80 if u.scheme == "http" else 443
    if not host or not HOST_RE.match(host):
        return None, None
    return host, port


def step_screen(n: int, body: str):
    return title("Новый CDN", f"шаг {n} из 3") + "\n\n" + body


@router.callback_query(F.data == "new")
async def cb_new(cb: CallbackQuery, db: DB, state: FSMContext):
    if not await need_api(cb, db):
        return
    await state.set_state(Create.name)
    await show(cb, step_screen(1, "<b>Название сервиса</b>\n<i>Например: arsi</i>"), kb(CANCEL()))


@router.message(Create.name, F.text)
async def msg_name(message: Message, state: FSMContext):
    name = message.text.strip()[:100]
    if not name:
        return
    await state.update_data(name=name)
    await state.set_state(Create.domain)
    rows = []
    s = slug(name)
    if s:
        rows.append([(f"{s}{FASTLY_SUFFIX}", "w:dom")])
    rows.append(CANCEL())
    await show(message, step_screen(2, row("Название", f"<b>{esc(name)}</b>") + "\n\n"
               "<b>Домен</b>\n<i>Например: arsi.global.ssl.fastly.net — можно написать просто «arsi»</i>"),
               kb(*rows))


async def _domain_chosen(event, state: FSMContext, domain: str):
    data = await state.get_data()
    if not DOMAIN_RE.match(domain):
        return await show(event, step_screen(2, f"✕ Некорректный домен: <code>{esc(domain)}</code>\n\n"
                          "Введите домен ещё раз:"), kb(CANCEL()))
    await state.update_data(domain=domain)
    await state.set_state(Create.host)
    await show(event, step_screen(3, row("Название", f"<b>{esc(data['name'])}</b>") + "\n"
               + row("Домен", esc(domain)) + "\n\n"
               "<b>Хост (origin)</b> — адрес вашего сервера: домен или IP.\n"
               "<i>По умолчанию порт 443 + TLS. Другой порт: example.com:80</i>"), kb(CANCEL()))


@router.callback_query(Create.domain, F.data == "w:dom")
async def cb_domain_suggest(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await _domain_chosen(cb, state, slug(data["name"]) + FASTLY_SUFFIX)


@router.message(Create.domain, F.text)
async def msg_domain(message: Message, state: FSMContext):
    await _domain_chosen(message, state, normalize_domain(message.text))


@router.message(Create.host, F.text)
async def msg_host(message: Message, state: FSMContext):
    host, port = parse_host(message.text)
    if not host:
        return await show(message, step_screen(3, f"✕ Не понял адрес: <code>{esc(message.text)}</code>\n\n"
                          "Введите домен или IP сервера:"), kb(CANCEL()))
    await state.update_data(host=host, port=port)
    await state.set_state(Create.confirm)
    data = await state.get_data()
    tls = "вкл" if port == 443 else "выкл"
    await show(message, title("Новый CDN", "проверьте") + "\n\n"
               + row("Название", f"<b>{esc(data['name'])}</b>") + "\n"
               + row("Домен", esc(data["domain"])) + "\n"
               + row("Хост", f"{esc(host)}:{port}") + "\n"
               + row("TLS к хосту", tls) + "\n\n"
               "<i>Остальные настройки — по умолчанию. Версия будет сразу активирована.</i>",
               kb([("✓ Создать", "w:go")], CANCEL()))


STEPS = ["Сервис", "Домен", "Хост", "Активация"]


def progress(done: int, failed: bool = False, err: str = "") -> str:
    lines = [title("Создание CDN"), ""]
    for i, s in enumerate(STEPS):
        if i < done:
            mark = "✓"
        elif i == done:
            mark = "✕" if failed else "◌"
        else:
            mark = "·"
        lines.append(f"{mark}  {s}")
    if err:
        lines += ["", f"<code>{esc(err)}</code>"]
    return "\n".join(lines)


@router.callback_query(Create.confirm, F.data == "w:go")
async def cb_go(cb: CallbackQuery, db: DB, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    api = await need_api(cb, db)
    if not api:
        return
    host, port = data["host"], data["port"]
    done, sid = 0, None
    try:
        await show(cb, progress(done))
        svc = await api.create_service(data["name"])
        sid = svc["id"]
        versions = svc.get("versions") or [{"number": 1}]
        v = versions[0]["number"]
        done = 1
        await show(cb, progress(done))

        await api.add_domain(sid, v, data["domain"])
        done = 2
        await show(cb, progress(done))

        backend = {"name": host, "address": host, "port": port}
        if port == 443:
            backend.update(use_ssl=True, ssl_cert_hostname=host, ssl_sni_hostname=host, ssl_check_cert=True)
        await api.add_backend(sid, v, **backend)
        done = 3
        await show(cb, progress(done))

        await api.activate(sid, v)
        done = 4
    except FastlyError as e:
        rolled = ""
        if sid and done < 4:
            with suppress(FastlyError):
                await api.delete_service(sid)
                rolled = "\n\n<i>Недоделанный сервис удалён — можно попробовать снова.</i>"
        return await show(cb, progress(done, True, e.msg) + rolled, kb([("↻ Заново", "new")], [("☰ Меню", "m")]))

    domain = data["domain"]
    dns = "" if domain.endswith(FASTLY_SUFFIX) else (
        "\n\n<i>Свой домен: добавьте CNAME на Fastly и выпустите TLS-сертификат в панели Fastly.</i>")
    await show(cb, progress(4) + "\n\n"
               + row("Адрес", f'<a href="https://{esc(domain)}">{esc(domain)}</a>') + "\n"
               + row("ID", f"<code>{sid}</code>") + dns,
               kb([("Открыть сервис →", f"s:{sid}")], [("☰ Меню", "m")]))
