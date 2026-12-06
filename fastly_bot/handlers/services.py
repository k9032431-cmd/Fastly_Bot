from __future__ import annotations

from contextlib import suppress

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..db import DB
from ..fastly import Fastly
from ..ui import (CANCEL, DEFAULT_VCL, MENU, Port, Snip, esc, kb, need_api, note_ok, row, show,
                  title)

router = Router(name="services")

PAGE = 8
SNIPPET_TYPES = ["recv", "deliver", "fetch", "miss", "hit", "pass", "error", "log", "hash", "init"]


def args(data: str) -> list:
    return data.split(":")[1:]


def on(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "null", "none")
    return bool(value)


def status_of(v: dict) -> str:
    if v.get("active"):
        return "● активна"
    if v.get("locked"):
        return "🔒 заблокирована"
    return "✎ черновик"


# =================== список сервисов ===================
async def services_view(api: Fastly, page: int = 0, note: str = ""):
    items = sorted(await api.services(), key=lambda s: (s.get("name") or "").lower())
    pages = max(1, (len(items) + PAGE - 1) // PAGE)
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE:(page + 1) * PAGE]

    text = (note_ok(note) if note else "") + title("Сервисы", str(len(items)))
    if not items:
        text += "\n\nПока нет ни одного CDN-сервиса."
    else:
        text += "\n\n<i>● активен   ○ не активирован</i>"

    rows = []
    for s in chunk:
        active = any(v.get("active") for v in s.get("versions") or [])
        rows.append([(f"{'●' if active else '○'}  {s.get('name')}", f"s:{s['id']}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(("‹", f"svc:{page - 1}"))
        nav.append((f"{page + 1} / {pages}", f"svc:{page}"))
        if page < pages - 1:
            nav.append(("›", f"svc:{page + 1}"))
        rows.append(nav)
    rows.append([("＋ Новый CDN", "new"), MENU[0]])
    return text, kb(*rows)


@router.callback_query(F.data == "svc")
@router.callback_query(F.data.startswith("svc:"))
async def cb_services(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if api:
        page = int(cb.data.split(":")[1]) if ":" in cb.data else 0
        await show(cb, *await services_view(api, page))


# =================== карточка сервиса ===================
async def service_view(api: Fastly, sid: str, note: str = ""):
    d = await api.service(sid)
    versions = sorted(d.get("versions") or [], key=lambda v: v["number"])
    active = next((v["number"] for v in versions if v.get("active")), None)
    latest = versions[-1] if versions else None
    shown = active or (latest["number"] if latest else 1)
    domains = await api.domains(sid, shown)

    lines = [title(d.get("name") or sid), f"<code>{sid}</code>", ""]
    lines.append(row("Статус", f"● активен · v{active}" if active else "○ не активирован"))
    draft = latest if latest and not latest.get("locked") and latest["number"] != active else None
    if draft:
        lines.append(row("Черновик", f"✎ v{draft['number']}"))
    if domains:
        lines.append("")
        for dm in domains:
            name = esc(dm["name"])
            lines.append(f'🌐 <a href="https://{name}">{name}</a>')

    rows = []
    if active:
        rows.append([(f"Открыть активную v{active}", f"v:{sid}:{active}")])
    if draft:
        rows.append([(f"✎ Продолжить черновик v{draft['number']}", f"v:{sid}:{draft['number']}")])
    base = active or (latest["number"] if latest else None)
    if base:
        rows.append([(f"⧉ Клонировать v{base} и изменить", f"cl:{sid}:{base}")])
    rows.append([("☰ Все версии", f"sv:{sid}")])
    rows.append([("↻ Очистить кэш", f"pg:{sid}"), ("✕ Удалить", f"del:{sid}")])
    rows.append([("← Сервисы", "svc")])
    return (note_ok(note) if note else "") + "\n".join(lines), kb(*rows)


@router.callback_query(F.data.startswith("s:"))
async def cb_service(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if api:
        await show(cb, *await service_view(api, args(cb.data)[0]))


# =================== версии ===================
@router.callback_query(F.data.startswith("sv:"))
async def cb_versions(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid = args(cb.data)[0]
    d = await api.service(sid)
    versions = sorted(d.get("versions") or [], key=lambda v: v["number"], reverse=True)
    text = title(d.get("name") or sid, "версии") + "\n\n<i>● активна   ✎ черновик   🔒 заблокирована</i>"
    rows = []
    for v in versions[:15]:
        mark = status_of(v).split()[0]
        comment = f" — {v['comment']}" if v.get("comment") else ""
        rows.append([(f"{mark}  v{v['number']}{comment}"[:60], f"v:{sid}:{v['number']}")])
    if len(versions) > 15:
        text += f"\n<i>Показаны последние 15 из {len(versions)}</i>"
    rows.append([("← К сервису", f"s:{sid}")])
    await show(cb, text, kb(*rows))


async def version_view(api: Fastly, sid: str, n: int, note: str = ""):
    info = await api.version(sid, n)
    svc_name = ""
    with suppress(Exception):
        svc_name = (await api.service(sid)).get("name") or ""
    domains = await api.domains(sid, n)
    backends = await api.backends(sid, n)
    snippets = await api.snippets(sid, n)
    editable = not info.get("locked") and not info.get("active")

    lines = [title(svc_name or sid, f"v{n}"), status_of(info)
             + ("" if editable else " · только просмотр"), ""]

    lines.append("<b>Домены</b>")
    lines += [esc(d["name"]) for d in domains] or ["<i>—</i>"]
    lines.append("")
    lines.append("<b>Хосты</b>")
    for b in backends:
        tls = " · TLS" if on(b.get("use_ssl")) else ""
        lines.append(f"{esc(b.get('address'))}:{b.get('port')}{tls}")
    if not backends:
        lines.append("<i>—</i>")
    lines.append("")
    lines.append("<b>VCL сниппеты</b>")
    for s in snippets:
        lines.append(f"{esc(s['name'])} <i>· {esc(s.get('type'))}</i>")
    if not snippets:
        lines.append("<i>—</i>")

    rows = []
    if editable:
        for i, b in enumerate(backends):
            rows.append([(f"⚙ Хост {b.get('address')} — порт {b.get('port')}", f"b:{sid}:{n}:{i}")])
    for i, s in enumerate(snippets):
        rows.append([(f"‹›  {s['name']}", f"sn:{sid}:{n}:{i}")])
    if editable:
        rows.append([("＋ VCL сниппет", f"sna:{sid}:{n}")])
        rows.append([(f"▶ Активировать v{n}", f"act:{sid}:{n}")])
    else:
        if not info.get("active"):
            rows.append([(f"▶ Активировать v{n} (откат)", f"act:{sid}:{n}")])
        lines += ["", "<i>Чтобы что-то изменить, клонируйте версию.</i>"]
    rows.append([(f"⧉ Клонировать v{n}", f"cl:{sid}:{n}")])
    rows.append([("← К сервису", f"s:{sid}")])
    return (note_ok(note) if note else "") + "\n".join(lines), kb(*rows)


@router.callback_query(F.data.startswith("v:"))
async def cb_version(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if api:
        sid, n = args(cb.data)
        await show(cb, *await version_view(api, sid, int(n)))


@router.callback_query(F.data.startswith("cl:"))
async def cb_clone(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n = args(cb.data)
    new = await api.clone(sid, int(n))
    await show(cb, *await version_view(api, sid, new["number"], f"Создана v{new['number']} из v{n}"))


@router.callback_query(F.data.startswith("act:"))
async def cb_activate_ask(cb: CallbackQuery):
    sid, n = args(cb.data)
    await show(cb, title(f"Активировать v{n}?") + "\n\n"
               "Версия станет боевой и начнёт обслуживать трафик. "
               "Текущая активная версия будет заменена.",
               kb([("▶ Активировать", f"actok:{sid}:{n}"), ("Отмена", f"v:{sid}:{n}")]))


@router.callback_query(F.data.startswith("actok:"))
async def cb_activate(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n = args(cb.data)
    await show(cb, title(f"Активация v{n}…") + "\n\n<i>Обычно это занимает несколько секунд.</i>")
    await api.activate(sid, int(n))
    await show(cb, *await service_view(api, sid, f"v{n} активна"))


# =================== хост (backend) ===================
async def _backend(api: Fastly, sid: str, n: int, i: int):
    backends = await api.backends(sid, n)
    if i >= len(backends):
        return None
    return backends[i]


async def backend_view(api: Fastly, sid: str, n: int, i: int, note: str = ""):
    b = await _backend(api, sid, n, i)
    if b is None:
        return await version_view(api, sid, n, "Хост не найден")
    port = b.get("port")
    tls = on(b.get("use_ssl"))
    override = b.get("override_host")
    lines = [title("Хост", f"v{n}"), "",
             row("Адрес", f"<b>{esc(b.get('address'))}</b>"),
             row("Порт", f"<b>{port}</b>"),
             row("TLS", "вкл" if tls else "выкл"),
             row("Override host", esc(override) if override else "—"),
             "", "<i>Выберите порт или введите свой:</i>"]
    p = f"{sid}:{n}:{i}"
    quick = [(("· " if port == q else "") + str(q), f"bq:{p}:{q}") for q in (80, 443, 8080, 8443)]
    rows = [
        quick,
        [("✎ Свой порт", f"bp:{p}")],
        [(f"TLS: {'вкл → выключить' if tls else 'выкл → включить'}", f"bt:{p}")],
        [(f"Override host: {'вкл → выключить' if override else 'выкл → включить'}", f"bo:{p}")],
        [(f"← Версия v{n}", f"v:{sid}:{n}")],
    ]
    return (note_ok(note) if note else "") + "\n".join(lines), kb(*rows)


@router.callback_query(F.data.startswith("b:"))
async def cb_backend(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if api:
        sid, n, i = args(cb.data)
        await show(cb, *await backend_view(api, sid, int(n), int(i)))


def _tls_fields(b: dict, on: bool) -> dict:
    addr = b.get("address")
    if on:
        return {"use_ssl": True, "ssl_check_cert": True,
                "ssl_cert_hostname": b.get("ssl_cert_hostname") or addr,
                "ssl_sni_hostname": b.get("ssl_sni_hostname") or addr}
    return {"use_ssl": False}


async def _set_port(api: Fastly, sid: str, n: int, i: int, port: int) -> str:
    b = await _backend(api, sid, n, i)
    if b is None:
        return "Хост не найден"
    data = {"port": port}
    if port in (443, 8443):
        data.update(_tls_fields(b, True))
    elif port in (80, 8080):
        data.update(_tls_fields(b, False))
    await api.update_backend(sid, n, b["name"], **data)
    return f"Порт: {port}"


@router.callback_query(F.data.startswith("bq:"))
async def cb_port_quick(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n, i, port = args(cb.data)
    note = await _set_port(api, sid, int(n), int(i), int(port))
    await show(cb, *await backend_view(api, sid, int(n), int(i), note))


@router.callback_query(F.data.startswith("bp:"))
async def cb_port_input(cb: CallbackQuery, state: FSMContext):
    sid, n, i = args(cb.data)
    await state.set_state(Port.value)
    await state.update_data(sid=sid, n=int(n), i=int(i))
    await show(cb, title("Порт хоста", f"v{n}") + "\n\nВведите номер порта (1–65535):",
               kb(CANCEL(f"b:{sid}:{n}:{i}")))


@router.message(Port.value, F.text)
async def msg_port(message: Message, db: DB, state: FSMContext):
    data = await state.get_data()
    sid, n, i = data["sid"], data["n"], data["i"]
    txt = message.text.strip()
    if not txt.isdigit() or not 1 <= int(txt) <= 65535:
        return await show(message, title("Порт хоста", f"v{n}") + "\n\n✕ Нужно число от 1 до 65535:",
                          kb(CANCEL(f"b:{sid}:{n}:{i}")))
    api = await need_api(message, db)
    if not api:
        return
    await state.clear()
    note = await _set_port(api, sid, n, i, int(txt))
    await show(message, *await backend_view(api, sid, n, i, note))


@router.callback_query(F.data.startswith("bt:"))
async def cb_tls(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n, i = args(cb.data)
    b = await _backend(api, sid, int(n), int(i))
    enable = not on(b.get("use_ssl"))
    await api.update_backend(sid, int(n), b["name"], **_tls_fields(b, enable))
    await show(cb, *await backend_view(api, sid, int(n), int(i), f"TLS {'включён' if enable else 'выключен'}"))


@router.callback_query(F.data.startswith("bo:"))
async def cb_override(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n, i = args(cb.data)
    b = await _backend(api, sid, int(n), int(i))
    enable = not b.get("override_host")
    await api.update_backend(sid, int(n), b["name"], override_host=b.get("address") if enable else "")
    await show(cb, *await backend_view(api, sid, int(n), int(i),
                                        f"Override host {'включён' if enable else 'выключен'}"))


# =================== VCL сниппеты ===================
@router.callback_query(F.data.startswith("sn:"))
async def cb_snippet(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n, i = args(cb.data)
    snippets = await api.snippets(sid, int(n))
    if int(i) >= len(snippets):
        return await show(cb, *await version_view(api, sid, int(n)))
    s = snippets[int(i)]
    info = await api.version(sid, int(n))
    editable = not info.get("locked") and not info.get("active")
    code = s.get("content") or ""
    if len(code) > 3000:
        code = code[:3000] + "\n…"
    text = (title(s["name"], f"VCL · v{n}") + "\n\n"
            + row("Тип", esc(s.get("type"))) + "\n" + row("Приоритет", esc(s.get("priority"))) + "\n\n"
            + f"<pre>{esc(code)}</pre>")
    rows = []
    if editable:
        rows.append([("✕ Удалить сниппет", f"snd:{sid}:{n}:{i}")])
    rows.append([(f"← Версия v{n}", f"v:{sid}:{n}")])
    await show(cb, text, kb(*rows))


@router.callback_query(F.data.startswith("snd:"))
async def cb_snippet_delete_ask(cb: CallbackQuery):
    sid, n, i = args(cb.data)
    await show(cb, title("Удалить сниппет?"),
               kb([("✕ Удалить", f"sndok:{sid}:{n}:{i}"), ("Отмена", f"sn:{sid}:{n}:{i}")]))


@router.callback_query(F.data.startswith("sndok:"))
async def cb_snippet_delete(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid, n, i = args(cb.data)
    snippets = await api.snippets(sid, int(n))
    name = snippets[int(i)]["name"] if int(i) < len(snippets) else None
    if name:
        await api.delete_snippet(sid, int(n), name)
    await show(cb, *await version_view(api, sid, int(n), f"Сниппет «{name}» удалён" if name else ""))


# --- добавление: название → тип → код ---
def snip_screen(n, step: int, body: str) -> str:
    return title("Новый VCL сниппет", f"v{n} · шаг {step} из 3") + "\n\n" + body


@router.callback_query(F.data.startswith("sna:"))
async def cb_snippet_add(cb: CallbackQuery, state: FSMContext):
    sid, n = args(cb.data)
    await state.set_state(Snip.name)
    await state.update_data(sid=sid, n=int(n))
    await show(cb, snip_screen(n, 1, "<b>Название</b>\n<i>Например: h3</i>"),
               kb([("h3_alt_svc", "w:snn")], CANCEL(f"v:{sid}:{n}")))


async def _snip_type(event, state: FSMContext, name: str):
    data = await state.get_data()
    sid, n = data["sid"], data["n"]
    await state.update_data(name=name)
    await state.set_state(Snip.type)
    types = [("recv ✓", "w:snt:recv")] + [(t, f"w:snt:{t}") for t in SNIPPET_TYPES[1:]]
    rows = [types[i:i + 4] for i in range(0, len(types), 4)]
    await show(event, snip_screen(n, 2, row("Название", f"<b>{esc(name)}</b>") + "\n\n"
               "<b>Где выполнять</b> (placement)\n<i>Для h3.alt_svc() нужен recv.</i>"),
               kb(*rows, CANCEL(f"v:{sid}:{n}")))


@router.callback_query(Snip.name, F.data == "w:snn")
async def cb_snippet_name_default(cb: CallbackQuery, state: FSMContext):
    await _snip_type(cb, state, "h3_alt_svc")


@router.message(Snip.name, F.text)
async def msg_snippet_name(message: Message, state: FSMContext):
    name = message.text.strip()[:255]
    if name:
        await _snip_type(message, state, name)


@router.callback_query(Snip.type, F.data.startswith("w:snt:"))
async def cb_snippet_type(cb: CallbackQuery, state: FSMContext):
    type_ = cb.data.split(":")[2]
    await state.update_data(type=type_)
    await state.set_state(Snip.code)
    data = await state.get_data()
    sid, n = data["sid"], data["n"]
    await show(cb, snip_screen(n, 3, row("Название", f"<b>{esc(data['name'])}</b>") + "\n"
               + row("Тип", type_) + "\n\n"
               "<b>VCL код</b> — отправьте сообщением или вставьте стандартный:\n"
               f"<pre>{esc(DEFAULT_VCL)}</pre>"),
               kb([("✓ Вставить стандартный", "w:snc")], CANCEL(f"v:{sid}:{n}")))


async def _snip_save(event, db: DB, state: FSMContext, code: str):
    data = await state.get_data()
    sid, n = data["sid"], data["n"]
    api = await need_api(event, db)
    if not api:
        return
    await state.clear()
    await api.add_snippet(sid, n, data["name"], data["type"], code)
    await show(event, *await version_view(api, sid, n, f"Сниппет «{data['name']}» добавлен"))


@router.callback_query(Snip.code, F.data == "w:snc")
async def cb_snippet_code_default(cb: CallbackQuery, db: DB, state: FSMContext):
    await _snip_save(cb, db, state, DEFAULT_VCL)


@router.message(Snip.code, F.text)
async def msg_snippet_code(message: Message, db: DB, state: FSMContext):
    await _snip_save(message, db, state, message.text)


# =================== кэш и удаление ===================
@router.callback_query(F.data.startswith("pg:"))
async def cb_purge_ask(cb: CallbackQuery):
    sid = args(cb.data)[0]
    await show(cb, title("Очистить весь кэш?") + "\n\n"
               "Все объекты будут удалены из кэша Fastly, запросы пойдут на хост.",
               kb([("↻ Очистить", f"pgok:{sid}"), ("Отмена", f"s:{sid}")]))


@router.callback_query(F.data.startswith("pgok:"))
async def cb_purge(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if api:
        sid = args(cb.data)[0]
        await api.purge_all(sid)
        await show(cb, *await service_view(api, sid, "Кэш очищен"))


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_ask(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid = args(cb.data)[0]
    d = await api.service(sid)
    await show(cb, title("Удалить сервис?") + f"\n\n<b>{esc(d.get('name'))}</b>\n<code>{sid}</code>\n\n"
               "Активная версия будет деактивирована, сервис удалён. Это необратимо.",
               kb([("✕ Удалить навсегда", f"delok:{sid}"), ("Отмена", f"s:{sid}")]))


@router.callback_query(F.data.startswith("delok:"))
async def cb_delete(cb: CallbackQuery, db: DB):
    api = await need_api(cb, db)
    if not api:
        return
    sid = args(cb.data)[0]
    d = await api.service(sid)
    active = next((v["number"] for v in d.get("versions") or [] if v.get("active")), None)
    if active:
        await api.deactivate(sid, active)
    await api.delete_service(sid)
    await show(cb, *await services_view(api, 0, f"Сервис «{d.get('name')}» удалён"))
