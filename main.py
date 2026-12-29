"""Entry point: Telegram bot (long polling), the reminder loop and the mini-app web server in one process."""
import asyncio
import logging
import signal
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo
from aiohttp import web

import db
import planner
from bot import Alerts, router, send
from config import config
from web import build_app


def _finished(job: asyncio.Task) -> None:
    if not job.cancelled() and job.exception():
        logging.error("sending reminders failed", exc_info=job.exception())


async def menu(bot: Bot) -> None:
    """The «Планер» button and the command list in the chat."""
    if config.webapp_url:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Планер", web_app=WebAppInfo(url=f"{config.webapp_url}/tg")))
        except Exception as e:  # a mistyped WEBAPP_URL must not stop the chat bot itself
            logging.error("WEBAPP_URL %r не подошёл, кнопка мини-приложения не включена: %s", config.webapp_url, e)
    try:
        await bot.set_my_commands([
            BotCommand(command="list", description="Дела"),
            BotCommand(command="buy", description="Покупки"),
            BotCommand(command="projects", description="Проекты"),
            BotCommand(command="season", description="Счёт: мы против забытых дел"),
            BotCommand(command="reminders", description="Тон напоминаний"),
            BotCommand(command="busy", description="Занятые дни"),
            BotCommand(command="invite", description="Позвать пару"),
            BotCommand(command="help", description="Как пользоваться"),
            BotCommand(command="privacy", description="Какие данные хранятся"),
            BotCommand(command="delete", description="Удалить мои данные"),
        ])
    except Exception as e:
        logging.warning("the command list was not set: %s", type(e).__name__)


async def poll(dp: Dispatcher, bot: Bot) -> None:
    """The chat. Without a connection to Telegram the app and its reminders go on, and the bot tries again."""
    while True:
        try:
            return await dp.start_polling(bot, close_bot_session=False, handle_signals=False)
        except (TelegramNetworkError, TelegramServerError) as e:
            logging.warning("no connection to Telegram (%s), next try in 30 s", type(e).__name__)
            await asyncio.sleep(30)


async def reminders(bot: Bot) -> None:
    """Once a minute: exact-time reminders, and after MORNING_HOUR the digest and nudges."""
    jobs: set = set()
    while True:
        try:
            # In the background: a Telegram that does not answer must not make the next minute's reminders late.
            job = asyncio.create_task(send(bot, planner.tick(db.local_now())))
            jobs.add(job)
            job.add_done_callback(_finished)
            job.add_done_callback(jobs.discard)
        except Exception:
            logging.exception("reminder tick failed")
        planner.last_tick = time.monotonic()
        try:
            await asyncio.to_thread(db.backup)
        except Exception:
            logging.exception("daily backup failed")
        await asyncio.sleep(60)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not config.bot_token:
        raise SystemExit("Не задан BOT_TOKEN")
    if not config.ai_enabled:
        logging.warning("YANDEX_API_KEY/YANDEX_FOLDER_ID не заданы: голос выключен, фразы разбираются простыми правилами")
    try:
        db.backup("start")  # a way back if this version's migrations go wrong
    except Exception:
        logging.exception("backup before start failed")
    db.init()

    bot = Bot(config.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
    if config.admin_ids:
        logging.getLogger().addHandler(Alerts(bot, config.admin_ids))
    runner = web.AppRunner(build_app(bot))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", config.port).start()
    loop = asyncio.create_task(reminders(bot))  # before anything that waits for Telegram
    setup = asyncio.create_task(menu(bot))
    dp = Dispatcher()
    dp.include_router(router)
    # Our own signals, not aiogram's: a stop must also work while poll() is waiting for Telegram to come back.
    stop, chat = asyncio.Event(), asyncio.create_task(poll(dp, bot))
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({chat, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if chat.done():
            chat.result()  # a wrong token and the like: stop with the error, as before
        else:
            try:
                await asyncio.wait_for(dp.stop_polling(), 5)  # let the message in hand be answered
            except (RuntimeError, asyncio.TimeoutError):  # not polling now, or stuck on the network
                pass
    finally:
        chat.cancel()
        stopping.cancel()
        loop.cancel()
        setup.cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
