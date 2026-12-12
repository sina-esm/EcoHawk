"""Verify scanner delivery against synthetic quotes in an isolated database."""

import argparse
import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from getpass import getpass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.request import getproxies, proxy_bypass

import django
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.utils.token import TokenValidationError
from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.management import call_command
from django.utils import timezone


def local_recipient(database, table):
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            f'SELECT DISTINCT chat_id FROM "{table}" WHERE enabled_since IS NOT NULL AND chat_id > 0'
        ).fetchall()
    if len(rows) != 1:
        raise SystemExit("Pass --chat-id to select your private Telegram chat.")
    return rows[0][0]


async def run_two_cycles(worker, send_message, telegram):
    calls = []

    async def next_cycle(_delay):
        calls.append(send_message.await_count)
        if len(calls) == 3:
            raise asyncio.CancelledError

    with patch.object(telegram, "asyncio", SimpleNamespace(sleep=next_cycle)):
        try:
            await worker(SimpleNamespace(send_message=send_message))
        except asyncio.CancelledError:
            pass
    return calls


async def send_live(token, telegram):
    proxies = getproxies()
    proxy = None if proxy_bypass("api.telegram.org") else (proxies.get("https") or proxies.get("all"))
    async with Bot(token, session=AiohttpSession(proxy=proxy)) as bot:
        message_ids = []

        async def send(chat_id, text, **kwargs):
            message = await bot.send_message(chat_id, text, request_timeout=15, **kwargs)
            message_ids.append(message.message_id)
            return message

        sender = AsyncMock(side_effect=send)
        calls = await run_two_cycles(telegram.deliver_coin_alerts, sender, telegram)
    return calls, message_ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Run both cycles with a simulated Telegram response.")
    mode.add_argument("--live", action="store_true", help="Send one labeled test message to the selected chat.")
    parser.add_argument("--hunt", action="store_true", help="Use a personal Bitcoin hunt for the delivery check.")
    parser.add_argument("--chat-id", type=int, help="Private recipient. Defaults to the sole active local subscription.")
    args = parser.parse_args()
    if args.chat_id is not None and args.chat_id <= 0:
        parser.error("--chat-id must identify a private chat.")

    os.environ.update(
        DJANGO_SETTINGS_MODULE="ecohawk.settings",
        DJANGO_DEBUG="1",
        ECOHAWK_DB_ENGINE="sqlite",
        ECOHAWK_RADAR_SOURCE="mock",
    )
    settings.DATABASES["default"]["NAME"] = ":memory:"
    django.setup()

    from ecohawk.market import telegram
    from ecohawk.market.models import CoinAlertEvent, Provider, ScanNotification, ScanSubscription
    from ecohawk.market.scan_alerts import configure_hunt, configure_scan_alert
    from ecohawk.market.services import DEMO_PROVIDER, store_quotes
    from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit

    chat_id = args.chat_id
    token = ""
    if args.live:
        if chat_id is None:
            try:
                database = Path(__file__).with_name("ecohawk.sqlite3").resolve()
                chat_id = local_recipient(database, ScanSubscription._meta.db_table)
            except sqlite3.Error:
                raise SystemExit("Could not read the local SQLite subscription. Pass --chat-id.") from None
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or getpass("Telegram bot token: ").strip()
    else:
        chat_id = chat_id or 123

    call_command("migrate", verbosity=0)
    provider, _ = Provider.objects.get_or_create(
        code=DEMO_PROVIDER, defaults={"name": "Scanner delivery test", "is_mock": True},
    )
    if args.hunt:
        configure_hunt(chat_id, Instrument.BTC_IRAN)
    else:
        configure_scan_alert(chat_id, True)
    now = timezone.now()
    quotes = []
    for hours in range(13, -1, -1):
        at = now - timedelta(hours=hours)
        quotes.append((str(hours), Quote(
            Instrument.BTC_IRAN, Decimal("100" if hours else "105"), Currency.TOMAN, Unit.BTC,
            QuoteKind.INDICATIVE, provider.code, at, at, True,
        )))
    store_quotes(provider, quotes)

    if args.live:
        try:
            calls, message_ids = async_to_sync(send_live)(token, telegram)
        except (TokenValidationError, ValueError):
            raise SystemExit("Invalid Telegram token or proxy configuration.") from None
    else:
        sender = AsyncMock()
        calls = async_to_sync(run_two_cycles)(telegram.deliver_coin_alerts, sender, telegram)
        message_ids = []
        if sender.await_count == 1:
            destination, body = sender.await_args.args
            keyboard = sender.await_args.kwargs["reply_markup"]
            if destination != chat_id or "دادهٔ آزمایشی" not in body or "5.00٪ بالا رفت" not in body:
                raise SystemExit("Unexpected scanner test message.")
            expected_buttons = ["home:open:btc"]
            if args.hunt:
                expected_buttons.append("home:hunt:stop:btc")
            if [button.callback_data for button in keyboard.inline_keyboard[0]] != expected_buttons:
                raise SystemExit("Unexpected scanner test action.")

    statuses = list(ScanNotification.objects.values_list("status", flat=True))
    print(f"Send requests by cycle: {calls[1] - calls[0]}, {calls[2] - calls[1]}.")
    if calls != [0, 1, 1] or statuses != [CoinAlertEvent.Status.SENT] or (args.live and len(message_ids) != 1):
        raise SystemExit(f"Scanner delivery check failed. Stored statuses: {statuses}.")
    if args.live:
        print(f"Telegram accepted one test message (message_id={message_ids[0]}).")
    else:
        print("Dry run passed with a simulated Telegram response.")


if __name__ == "__main__":
    main()
