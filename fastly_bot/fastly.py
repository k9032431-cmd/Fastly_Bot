"""Минимальный асинхронный клиент Fastly API (https://www.fastly.com/documentation/reference/api/)."""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import httpx

API = "https://api.fastly.com"
_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=API,
            timeout=httpx.Timeout(60, connect=15),
            headers={"Accept": "application/json", "User-Agent": "fastly-telegram-bot/1.0"},
        )
    return _client


async def close() -> None:
    if _client is not None:
        await _client.aclose()


class FastlyError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status
        self.msg = msg

    @property
    def needs_otp(self) -> bool:
        m = self.msg.lower()
        return any(k in m for k in ("otp", "2fa", "two-factor", "two factor", "2-factor"))


def _form(data: Optional[dict]) -> Optional[dict]:
    if data is None:
        return None
    out = {}
    for k, v in data.items():
        if v is None:
            continue
        out[k] = int(v) if isinstance(v, bool) else v
    return out


async def _request(method: str, path: str, token: str = None, data: dict = None,
                   params: dict = None, headers: dict = None):
    h = dict(headers or {})
    if token:
        h["Fastly-Key"] = token
    try:
        r = await _http().request(method, path, data=_form(data), params=params, headers=h)
    except httpx.HTTPError as e:
        raise FastlyError(0, f"нет связи с api.fastly.com ({e.__class__.__name__})") from e

    if r.status_code >= 400:
        msg = r.text.strip() or r.reason_phrase
        try:
            j = r.json()
            msg = j.get("msg") or j.get("message") or msg
            detail = j.get("detail")
            if detail and detail != msg:
                msg = f"{msg} — {detail}"
        except ValueError:
            pass
        raise FastlyError(r.status_code, str(msg)[:600])

    if not r.content:
        return None
    try:
        return r.json()
    except ValueError:
        return r.text


async def create_token(email: str, password: str, otp: str = None) -> dict:
    """Вход по email + пароль: Fastly выдаёт API-токен (пароль нигде не хранится)."""
    headers = {"Fastly-OTP": otp} if otp else None
    return await _request(
        "POST", "/tokens",
        data={"username": email, "password": password, "name": "Telegram CDN bot", "scope": "global"},
        headers=headers,
    )


def _n(name: str) -> str:
    return quote(name, safe="")


class Fastly:
    def __init__(self, token: str):
        self.token = token

    async def _r(self, method, path, **kw):
        return await _request(method, path, self.token, **kw)

    # ---------- аккаунт ----------
    async def current_user(self) -> dict:
        return await self._r("GET", "/current_user")

    async def current_customer(self) -> dict:
        return await self._r("GET", "/current_customer")

    async def revoke_self(self) -> None:
        await self._r("DELETE", "/tokens/self")

    # ---------- сервисы ----------
    async def services(self) -> list:
        out, page = [], 1
        while True:
            chunk = await self._r("GET", "/service", params={"page": page, "per_page": 100}) or []
            out.extend(chunk)
            if len(chunk) < 100:
                return out
            page += 1

    async def service(self, sid: str) -> dict:
        return await self._r("GET", f"/service/{sid}/details")

    async def create_service(self, name: str) -> dict:
        return await self._r("POST", "/service", data={"name": name, "type": "vcl"})

    async def delete_service(self, sid: str) -> None:
        await self._r("DELETE", f"/service/{sid}")

    async def purge_all(self, sid: str) -> None:
        await self._r("POST", f"/service/{sid}/purge_all")

    # ---------- версии ----------
    async def version(self, sid: str, v: int) -> dict:
        return await self._r("GET", f"/service/{sid}/version/{v}")

    async def clone(self, sid: str, v: int) -> dict:
        return await self._r("PUT", f"/service/{sid}/version/{v}/clone")

    async def activate(self, sid: str, v: int) -> dict:
        return await self._r("PUT", f"/service/{sid}/version/{v}/activate")

    async def deactivate(self, sid: str, v: int) -> dict:
        return await self._r("PUT", f"/service/{sid}/version/{v}/deactivate")

    # ---------- домены ----------
    async def domains(self, sid: str, v: int) -> list:
        return await self._r("GET", f"/service/{sid}/version/{v}/domain") or []

    async def add_domain(self, sid: str, v: int, name: str) -> dict:
        return await self._r("POST", f"/service/{sid}/version/{v}/domain", data={"name": name})

    # ---------- хосты (backends) ----------
    async def backends(self, sid: str, v: int) -> list:
        return await self._r("GET", f"/service/{sid}/version/{v}/backend") or []

    async def add_backend(self, sid: str, v: int, **data) -> dict:
        return await self._r("POST", f"/service/{sid}/version/{v}/backend", data=data)

    async def update_backend(self, sid: str, v: int, name: str, **data) -> dict:
        return await self._r("PUT", f"/service/{sid}/version/{v}/backend/{_n(name)}", data=data)

    # ---------- VCL сниппеты ----------
    async def snippets(self, sid: str, v: int) -> list:
        return await self._r("GET", f"/service/{sid}/version/{v}/snippet") or []

    async def add_snippet(self, sid: str, v: int, name: str, type_: str, content: str,
                          priority: int = 100) -> dict:
        return await self._r("POST", f"/service/{sid}/version/{v}/snippet", data={
            "name": name, "type": type_, "content": content, "priority": priority, "dynamic": 0,
        })

    async def delete_snippet(self, sid: str, v: int, name: str) -> None:
        await self._r("DELETE", f"/service/{sid}/version/{v}/snippet/{_n(name)}")
