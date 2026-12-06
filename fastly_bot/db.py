from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import aiosqlite
from cryptography.fernet import Fernet

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id          INTEGER PRIMARY KEY,
    name           TEXT,
    username       TEXT,
    added_at       INTEGER,
    active_account INTEGER
);
CREATE TABLE IF NOT EXISTS requests (
    tg_id      INTEGER PRIMARY KEY,
    name       TEXT,
    username   TEXT,
    created_at INTEGER
);
CREATE TABLE IF NOT EXISTS accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner      INTEGER NOT NULL,
    label      TEXT,
    email      TEXT,
    kind       TEXT,
    token      TEXT NOT NULL,
    created_at INTEGER
);
"""


@dataclass
class Account:
    id: int
    owner: int
    label: str
    email: str
    kind: str  # "token" | "login"
    token: str


class DB:
    def __init__(self, path, secret: str):
        self.path = str(path)
        self.fernet = Fernet(secret.encode())
        self.conn: Optional[aiosqlite.Connection] = None

    async def init(self) -> None:
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    async def _one(self, sql, *args):
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    async def _all(self, sql, *args):
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchall()

    async def _exec(self, sql, *args):
        await self.conn.execute(sql, args)
        await self.conn.commit()

    # ---------- users ----------
    async def is_user(self, tg_id: int) -> bool:
        return await self._one("SELECT 1 FROM users WHERE tg_id=?", tg_id) is not None

    async def add_user(self, tg_id: int, name: str = None, username: str = None) -> None:
        await self._exec(
            "INSERT INTO users(tg_id, name, username, added_at) VALUES(?,?,?,?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name=COALESCE(excluded.name, name), "
            "username=COALESCE(excluded.username, username)",
            tg_id, name, username, int(time.time()),
        )

    async def get_user(self, tg_id: int):
        return await self._one("SELECT * FROM users WHERE tg_id=?", tg_id)

    async def list_users(self):
        return await self._all("SELECT * FROM users ORDER BY added_at")

    async def remove_user(self, tg_id: int) -> None:
        await self.conn.execute("DELETE FROM accounts WHERE owner=?", (tg_id,))
        await self.conn.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
        await self.conn.commit()

    # ---------- access requests ----------
    async def add_request(self, tg_id: int, name: str, username: str) -> bool:
        if await self._one("SELECT 1 FROM requests WHERE tg_id=?", tg_id):
            return False
        await self._exec("INSERT INTO requests VALUES(?,?,?,?)", tg_id, name, username, int(time.time()))
        return True

    async def list_requests(self):
        return await self._all("SELECT * FROM requests ORDER BY created_at")

    async def pop_request(self, tg_id: int):
        row = await self._one("SELECT * FROM requests WHERE tg_id=?", tg_id)
        await self._exec("DELETE FROM requests WHERE tg_id=?", tg_id)
        return row

    # ---------- Fastly accounts ----------
    def _acc(self, row) -> Account:
        return Account(row["id"], row["owner"], row["label"] or "", row["email"] or "",
                       row["kind"] or "token", self.fernet.decrypt(row["token"].encode()).decode())

    async def add_account(self, owner: int, label: str, email: str, token: str, kind: str) -> int:
        enc = self.fernet.encrypt(token.encode()).decode()
        cur = await self.conn.execute(
            "INSERT INTO accounts(owner, label, email, kind, token, created_at) VALUES(?,?,?,?,?,?)",
            (owner, label, email, kind, enc, int(time.time())),
        )
        acc_id = cur.lastrowid
        await self.conn.execute("UPDATE users SET active_account=? WHERE tg_id=?", (acc_id, owner))
        await self.conn.commit()
        return acc_id

    async def accounts(self, owner: int) -> list:
        rows = await self._all("SELECT * FROM accounts WHERE owner=? ORDER BY id", owner)
        return [self._acc(r) for r in rows]

    async def account(self, owner: int, acc_id: int) -> Optional[Account]:
        row = await self._one("SELECT * FROM accounts WHERE owner=? AND id=?", owner, acc_id)
        return self._acc(row) if row else None

    async def count_accounts(self, owner: int) -> int:
        row = await self._one("SELECT COUNT(*) AS n FROM accounts WHERE owner=?", owner)
        return row["n"]

    async def delete_account(self, owner: int, acc_id: int) -> None:
        await self._exec("DELETE FROM accounts WHERE owner=? AND id=?", owner, acc_id)
        user = await self.get_user(owner)
        if user and user["active_account"] == acc_id:
            first = await self._one("SELECT id FROM accounts WHERE owner=? ORDER BY id LIMIT 1", owner)
            await self._exec("UPDATE users SET active_account=? WHERE tg_id=?", first["id"] if first else None, owner)

    async def set_active(self, owner: int, acc_id: int) -> None:
        await self._exec("UPDATE users SET active_account=? WHERE tg_id=?", acc_id, owner)

    async def active_account(self, owner: int) -> Optional[Account]:
        user = await self.get_user(owner)
        if user and user["active_account"]:
            acc = await self.account(owner, user["active_account"])
            if acc:
                return acc
        accs = await self.accounts(owner)
        if accs:
            await self.set_active(owner, accs[0].id)
            return accs[0]
        return None
