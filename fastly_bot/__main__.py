from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, LinkPreviewOptions

from . import config, fastly
from .db import DB
from .handlers import accounts, admin, common, create, services


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg = config.load()
    db = DB(cfg.db_path, cfg.secret_key)
    await db.init()
    for admin_id in cfg.admin_ids:
        await db.add_user(admin_id)

    bot = Bot(cfg.bot_token, default=DefaultBotProperties(
        parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True)))
    dp = Dispatcher(storage=MemoryStorage(), db=db, cfg=cfg)

    access = common.Access()
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)

    dp.include_routers(common.router, admin.router, accounts.router, create.router,
                       services.router, common.fallback)

    await bot.set_my_commands([BotCommand(command="start", description="Главное меню")])
    logging.info("Bot started, admins: %s", ", ".join(map(str, cfg.admin_ids)))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await fastly.close()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
