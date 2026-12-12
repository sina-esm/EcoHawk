import asyncio
import os
from urllib.request import getproxies, proxy_bypass

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, MenuButtonCommands
from aiogram.utils.token import TokenValidationError
from django.core.management.base import BaseCommand, CommandError

from ecohawk.market.telegram import BOT_COMMANDS, deliver_coin_alerts, router
from ecohawk.market.telegram_brand import BOT_DESCRIPTION, BOT_SHORT_DESCRIPTION
from ecohawk.market.telegram_boards import maintain_boards


class Command(BaseCommand):
    help = "Run the EcoHawk Telegram client in long-polling mode."

    def handle(self, *args, **options):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise CommandError("Set TELEGRAM_BOT_TOKEN before starting the bot")
        proxies = getproxies()
        proxy = None if proxy_bypass("api.telegram.org") else (proxies.get("https") or proxies.get("all"))
        try:
            session = AiohttpSession(proxy=proxy)
        except ValueError:
            raise CommandError("The configured proxy for Telegram is invalid or unsupported") from None
        try:
            bot = Bot(token, session=session)
        except TokenValidationError:
            raise CommandError("TELEGRAM_BOT_TOKEN has an invalid format") from None
        try:
            asyncio.run(self.poll(bot))
        except KeyboardInterrupt:
            return

    async def poll(self, bot: Bot) -> None:
        dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
        dispatcher.include_router(router)
        async with bot:
            try:
                identity = await asyncio.wait_for(bot.me(), timeout=12)
                webhook = await bot.get_webhook_info(request_timeout=10)
            except TelegramUnauthorizedError:
                raise CommandError("Telegram rejected TELEGRAM_BOT_TOKEN") from None
            except (TimeoutError, TelegramNetworkError):
                raise CommandError("Could not reach Telegram Bot API. Check the system proxy or HTTPS_PROXY.") from None
            except TelegramAPIError:
                raise CommandError("Telegram returned an error while checking the bot connection") from None

            if webhook.url:
                raise CommandError("This bot has an active webhook. Long polling requires a bot without a webhook.")
            self.stdout.write(self.style.SUCCESS(f"Connected to Telegram as @{identity.username}."))
            if not identity.supports_inline_queries or not identity.can_join_groups:
                try:
                    await bot.set_my_settings(
                        supports_inline_queries=True,
                        inline_query_placeholder="نماد یا مقدار، مثل ۵۰۰ تتر",
                        can_join_groups=True,
                        request_timeout=8,
                    )
                except TelegramAPIError:
                    self.stderr.write(self.style.WARNING(
                        "Could not enable inline rates or group access. Check /setinline and /setjoingroups in BotFather."
                    ))
            try:
                await bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeAllPrivateChats(), request_timeout=8)
                await bot.set_chat_menu_button(menu_button=MenuButtonCommands(), request_timeout=8)
                group_commands = [command for command in BOT_COMMANDS if command.command == "summary"]
                group_commands.append(BotCommand(command="board", description="تابلوی قیمت گروه"))
                await bot.set_my_commands(group_commands, scope=BotCommandScopeAllGroupChats(), request_timeout=8)
            except TelegramAPIError:
                self.stderr.write(self.style.WARNING("Could not update the Telegram command menu. Polling will continue."))
            try:
                await bot.set_my_description(description=BOT_DESCRIPTION, request_timeout=8)
                await bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION, request_timeout=8)
            except TelegramAPIError:
                self.stderr.write(self.style.WARNING("Could not update the Telegram bot description. Polling will continue."))
            workers = (asyncio.create_task(deliver_coin_alerts(bot)), asyncio.create_task(maintain_boards(bot)))
            try:
                await dispatcher.start_polling(
                    bot,
                    allowed_updates=dispatcher.resolve_used_update_types(),
                    close_bot_session=False,
                )
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
