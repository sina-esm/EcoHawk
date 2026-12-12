"""Telegram entry points for forwarded offers and inline rate cards."""

from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery, InlineQueryResultArticle,
    InputTextMessageContent, Message,
)
from asgiref.sync import sync_to_async
from django.utils import timezone

from ecohawk.valuation import Currency

from .price_tools import ASSETS, DEFAULT_SYMBOLS, in_toman, parse_price_offer, parse_quantity_request
from .services import MARKET_NAMES, load_market_quotes, load_quote_history, quote_is_stale


router = Router(name="price-tools")
TEHRAN = ZoneInfo("Asia/Tehran")
CURRENCY_NAMES = {Currency.TOMAN: "تومان", Currency.IRR: "ریال", Currency.USD: "دلار"}
DEAL_HELP = (
    "پیام قیمت صراف را فوروارد کن یا به این شکل بفرست\n"
    "۵۰۰ تتر، هر تتر ۹۲٬۵۰۰ تومان، کارمزد ۲۵ هزار\n\n"
    "تتر، دلار و طلای ۱۸ عیار پشتیبانی می‌شوند."
)


class DealInput(StatesGroup):
    offer = State()
    currency = State()


def amount_text(amount):
    text = format(amount, ",f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def rate_time(quote, as_of):
    local_time = quote.observed_at.astimezone(TEHRAN)
    status = " · نرخ قدیمی" if quote_is_stale(quote, as_of=as_of) else ""
    return f"{local_time:%Y-%m-%d %H:%M} تهران{status}"


def deal_result(offer, currency):
    as_of = timezone.now()
    is_mock, quotes = load_market_quotes(as_of=as_of)
    total = offer.total_toman(currency)
    title = f"🧾 <b>قیمت‌سنج · {MARKET_NAMES[offer.instrument]}</b>"
    lines = [title, f"مقدار · {amount_text(offer.quantity)}"]
    if is_mock:
        lines.append("دادهٔ آزمایشی")
    with localcontext() as context:
        context.prec = 70
        lines.extend((
            f"مبلغ نهایی با کارمزد · <b>{amount_text(total)} تومان</b>",
            f"نرخ تمام‌شدهٔ هر واحد · {amount_text((total / offer.quantity).quantize(Decimal('0.01')))} تومان",
        ))
        quote = quotes.get(offer.instrument)
        if quote is None:
            lines.append("نرخ مرجع بازار · —")
        else:
            market_total = offer.quantity * in_toman(quote.price, quote.currency)
            difference = total - market_total
            lines.append(f"معادل با آخرین نرخ بازار · {amount_text(market_total)} تومان")
            if difference:
                direction = "بالاتر" if difference > 0 else "پایین‌تر"
                lines.append(f"پیشنهاد · <b>{amount_text(abs(difference))} تومان {direction}</b>")
            else:
                lines.append("پیشنهاد با معادل بازار برابر است.")
            lines.append(f"زمان نرخ مرجع · {rate_time(quote, as_of)}")
    return "\n".join(lines)


async def check_offer(message: Message, text: str, state: FSMContext) -> None:
    offer = parse_price_offer(text)
    if offer is None:
        await state.clear()
        await state.set_state(DealInput.offer)
        await message.answer(DEAL_HELP)
    elif offer.currency is None:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="تومان", callback_data="deal:toman"),
            InlineKeyboardButton(text="ریال", callback_data="deal:IRR"),
        ]])
        prompt = await message.answer("قیمت واحد در پیام به تومان است یا ریال؟", reply_markup=keyboard)
        await state.set_data({"offer": text, "prompt_id": prompt.message_id})
        await state.set_state(DealInput.currency)
    else:
        await state.clear()
        await message.answer(await sync_to_async(deal_result)(offer, offer.currency), parse_mode=ParseMode.HTML)


@router.message(Command("deal"), F.chat.type == "private")
async def deal_command(message: Message, command: CommandObject, state: FSMContext) -> None:
    await check_offer(message, command.args or "", state)


@router.message(F.chat.type == "private", F.forward_origin, F.text | F.caption)
@router.message(DealInput.offer, F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def deal_text(message: Message, state: FSMContext) -> None:
    await check_offer(message, message.text or message.caption, state)


@router.callback_query(F.data.in_({"deal:toman", "deal:IRR"}), F.message.chat.type == "private")
async def deal_currency(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    message = callback.message
    offer = parse_price_offer(data.get("offer", ""))
    if (
        not isinstance(message, Message) or message.message_id != data.get("prompt_id") or offer is None
        or await state.get_state() != DealInput.currency.state
    ):
        await callback.answer("برای بررسی دوباره، پیام قیمت را فوروارد کن.", show_alert=True)
        return
    await callback.answer()
    currency = Currency(callback.data.removeprefix("deal:"))
    result = await sync_to_async(deal_result)(offer, currency)
    await message.edit_text(result, parse_mode=ParseMode.HTML)
    await state.clear()


def inline_cards(text):
    as_of = timezone.now()
    asset, quantity = parse_quantity_request(text)
    if text.strip() and asset is None:
        return []
    instruments = (asset,) if asset is not None else tuple(ASSETS[symbol] for symbol in DEFAULT_SYMBOLS)
    cards = []
    with localcontext() as context:
        context.prec = 70
        for instrument in instruments:
            history = load_quote_history(instrument, as_of=as_of)
            quote = history.latest
            if quote is None:
                continue
            name = MARKET_NAMES[instrument]
            unit = CURRENCY_NAMES[quote.currency]
            rate = f"{amount_text(quote.price)} {unit}"
            lines = [f"EcoHawk · <b>{name}</b>", f"نرخ هر واحد · <b>{rate}</b>"]
            if quantity != 1:
                lines.append(f"{amount_text(quantity)} واحد · <b>{amount_text(quantity * quote.price)} {unit}</b>")
            if history.change_percent is not None:
                lines.append(f"تغییر ۲۴ساعته تا زمان نرخ · {history.change_percent:+.2f}٪")
            lines.append(rate_time(quote, as_of))
            if history.is_mock:
                lines.append("دادهٔ آزمایشی")
            cards.append((instrument, name, rate, "\n".join(lines)))
    return cards


@router.inline_query()
async def inline_rate(query: InlineQuery, bot: Bot) -> None:
    cards = await sync_to_async(inline_cards)(query.query)
    results = []
    if cards:
        username = (await bot.me()).username
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="بازکردن EcoHawk", url=f"https://t.me/{username}"),
        ]]) if username else None
        results = [
            InlineQueryResultArticle(
                id=instrument.value, title=name, description=price, reply_markup=keyboard,
                input_message_content=InputTextMessageContent(message_text=text, parse_mode=ParseMode.HTML),
            )
            for instrument, name, price, text in cards
        ]
    await query.answer(results=results, cache_time=10, is_personal=True)
