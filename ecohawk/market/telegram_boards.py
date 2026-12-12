"""Maintain one rate board message per Telegram group."""

import asyncio
import logging
from collections import defaultdict

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import DatabaseError, close_old_connections
from django.utils import timezone

from ecohawk.valuation import Instrument

from .models import GroupRateBoard
from .price_tools import ASSETS, DEFAULT_SYMBOLS, lookup_asset
from .services import MARKET_NAMES, load_market_quotes
from .telegram_price_tools import CURRENCY_NAMES, amount_text, rate_time


router = Router(name="rate-boards")
logger = logging.getLogger(__name__)
board_locks = defaultdict(asyncio.Lock)
BOARD_HELP = "نمونه /board usd usdt gold\nحداکثر شش دارایی را با نماد یا با جداکنندهٔ «،» بفرست. /board off به‌روزرسانی را متوقف می‌کند."


def board_text(instruments, *, as_of, is_mock, quotes):
    sections = ["<b>EcoHawk · تابلوی قیمت گروه</b>"]
    if is_mock:
        sections[0] += "\nدادهٔ آزمایشی"
    for instrument in instruments:
        name = MARKET_NAMES[instrument]
        quote = quotes.get(instrument)
        if quote is None:
            sections.append(f"{name} · —")
            continue
        amount = f"{amount_text(quote.price)} {CURRENCY_NAMES[quote.currency]}"
        sections.append(f"{name} · <b>{amount}</b>\n<i>{rate_time(quote, as_of)}</i>")
    return "\n\n".join(sections)


async def is_group_admin(message: Message, bot: Bot) -> bool:
    if message.sender_chat is not None:
        return message.sender_chat.id == message.chat.id
    if message.from_user is None:
        return False
    member = await bot.get_chat_member(message.chat.id, message.from_user.id, request_timeout=12)
    return member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)


async def edit_board(bot: Bot, board: GroupRateBoard, text: str) -> bool:
    if board.last_text == text:
        return True
    try:
        await bot.edit_message_text(
            text,
            chat_id=board.chat_id,
            message_id=board.message_id,
            parse_mode=ParseMode.HTML,
            request_timeout=12,
        )
    except TelegramBadRequest as exc:
        if "message to edit not found" in exc.message.lower() or "message can't be edited" in exc.message.lower():
            return False
        if "message is not modified" not in exc.message.lower():
            raise
    return True


@router.message(Command("board"), F.chat.type.in_({"group", "supergroup"}))
async def board_command(message: Message, command: CommandObject, bot: Bot) -> None:
    try:
        if not await is_group_admin(message, bot):
            await message.answer("مدیر گروه می‌تواند تابلوی قیمت را تنظیم کند.")
            return
    except TelegramAPIError:
        await message.answer("برای بررسی دسترسی و سنجاق تابلو، EcoHawk را مدیر گروه کن.")
        return

    argument = (command.args or "").strip()
    stopping = argument.casefold() == "off"
    parts = argument.replace("،", ",").split(",") if "," in argument or "،" in argument else argument.split()
    instruments = tuple(dict.fromkeys(lookup_asset(part) for part in parts)) if parts else tuple(
        ASSETS[symbol] for symbol in DEFAULT_SYMBOLS
    )
    if not stopping and (None in instruments or len(instruments) > 6):
        await message.answer(BOARD_HELP)
        return

    chat_id = message.chat.id
    async with board_locks[chat_id]:
        board = await GroupRateBoard.objects.filter(chat_id=chat_id).afirst()
        if stopping:
            if board:
                await board.adelete()
                try:
                    await edit_board(bot, board, "<b>EcoHawk · به‌روزرسانی تابلوی قیمت متوقف شد.</b>")
                except TelegramAPIError:
                    logger.warning("Could not mark a stopped rate board in Telegram")
            await message.answer("به‌روزرسانی تابلوی گروه متوقف شد.")
            return

        if board and not argument:
            instruments = tuple(Instrument(instrument) for instrument in board.instruments)
        as_of = timezone.now()
        is_mock, quotes = await sync_to_async(load_market_quotes)(as_of=as_of)
        text = board_text(instruments, as_of=as_of, is_mock=is_mock, quotes=quotes)
        try:
            if board is None or not await edit_board(bot, board, text):
                sent = await bot.send_message(
                    chat_id, text, parse_mode=ParseMode.HTML, request_timeout=12,
                )
                message_id = sent.message_id
            else:
                message_id = board.message_id
        except TelegramAPIError:
            await message.answer("ثبت تابلو انجام نشد. دوباره /board را امتحان کن.")
            return
        await GroupRateBoard.objects.aupdate_or_create(
            chat_id=chat_id,
            defaults={
                "is_mock": is_mock, "message_id": message_id,
                "instruments": [instrument.value for instrument in instruments], "last_text": text,
            },
        )
        try:
            await bot.pin_chat_message(chat_id, message_id, disable_notification=True, request_timeout=12)
        except TelegramAPIError:
            await message.answer("تابلو آماده است. مدیر گروه می‌تواند همان پیام را سنجاق کند.")


async def refresh_boards(bot: Bot) -> None:
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    active = GroupRateBoard.objects.filter(is_mock=is_mock)
    versions = {chat_id: (key, last_text) async for chat_id, key, last_text in active.values_list("chat_id", "pk", "last_text")}
    if not versions:
        return
    as_of = timezone.now()
    _, quotes = await sync_to_async(load_market_quotes)(as_of=as_of)
    for chat_id, version in versions.items():
        async with board_locks[chat_id]:
            board = await active.filter(chat_id=chat_id).afirst()
            if board is None or (board.pk, board.last_text) != version:
                continue
            instruments = tuple(Instrument(instrument) for instrument in board.instruments)
            text = board_text(instruments, as_of=as_of, is_mock=is_mock, quotes=quotes)
            if text == board.last_text:
                continue
            try:
                available = await edit_board(bot, board, text)
            except TelegramForbiddenError:
                available = False
            except TelegramRetryAfter:
                raise
            except TelegramAPIError:
                logger.warning("Telegram could not refresh a rate board")
                continue
            if available:
                board.last_text = text
                await board.asave(update_fields=("last_text",))
            else:
                await board.adelete()


async def maintain_boards(bot: Bot) -> None:
    delay = 60
    while True:
        await asyncio.sleep(delay)
        delay = 60
        try:
            await sync_to_async(close_old_connections)()
            await refresh_boards(bot)
        except TelegramRetryAfter as exc:
            delay = max(delay, exc.retry_after)
        except DatabaseError:
            logger.warning("Rate board worker could not access the database")
