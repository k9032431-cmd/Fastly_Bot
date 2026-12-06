from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: frozenset
    secret_key: str
    db_path: Path


def load() -> Config:
    _load_env(ROOT / ".env")

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN не задан (.env)")

    admins = frozenset(
        int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.isdigit()
    )
    if not admins:
        raise SystemExit("ADMIN_ID не задан (.env)")

    secret = os.environ.get("SECRET_KEY", "").strip()
    if not secret:
        raise SystemExit("SECRET_KEY не задан (.env). Сгенерируйте: python -c "
                         "\"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"")

    db_path = Path(os.environ.get("DB_PATH", "data/bot.db"))
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)

    return Config(token, admins, secret, db_path)
