import asyncio
import logging
from datetime import timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message,
    InputMediaPhoto,
)
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.paginator import Paginator
from django.db import DatabaseError, close_old_connections
from django.utils import timezone

from ecohawk.valuation import Currency, Instrument, Quote, Unit, Valuation, ValuationBasis, ValuationUnavailable

from .alerts import claim_notification, configure_alert, current_alert, evaluate_alerts, finish_notification, parse_threshold
from .models import TelegramUser
from .charts import render_price_chart
from .currency_catalog import CRYPTO_MARKETS, CURRENCY_GROUPS
from .scanner import MIN_BASELINE, scan_market
from .scan_alerts import (
    active_hunts, claim_scan_notification, configure_hunt, configure_scan_alert, evaluate_scan_alerts,
    finish_scan_notification, scan_alert_enabled,
)
from .services import (
    MARKET_NAMES,
    RADAR_INSTRUMENTS,
    RadarSnapshot,
    load_crypto_quotes,
    load_market_quotes,
    load_quote_history,
    load_quote_series,
    load_radar,
    quote_is_stale,
)
from .telegram_brand import ABOUT_IMAGE, CREATOR_URL, SLOGANS, TAGLINE
from .telegram_boards import router as boards_router
from .telegram_price_tools import check_offer, router as price_tools_router
from .watchlist import is_watched, set_watched, watchlist_instruments


router = Router(name="market-radar")
router.include_routers(price_tools_router, boards_router)
logger = logging.getLogger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")
ASSET_VIEWS = {
    "gold": Instrument.GOLD_18_IRAN,
    "coin": Instrument.IMAMI_COIN_IRAN,
}
WELCOME_IMAGE = Path(__file__).with_name("media") / "welcome.png"
WATCHLIST_IMAGE = WELCOME_IMAGE.with_name("watchlist-radar.png")
MENU_GROUPS = {
    "fiat": ("ارزها", tuple(CURRENCY_GROUPS["fiat"])),
    "tether": ("تتر", tuple(CURRENCY_GROUPS["tether"])),
    "bitcoin": ("بیت‌کوین", tuple(CURRENCY_GROUPS["bitcoin"])),
    "altcoins": ("آلت‌کوین‌ها", tuple(CURRENCY_GROUPS["altcoins"])),
    "metals": ("طلا و سکه", ("gold", "coin", "xau")),
}
BOT_COMMANDS = [
    BotCommand(command=command, description=description)
    for command, description in (
        ("start", "منوی اصلی EcoHawk"),
        ("summary", "خلاصهٔ قیمت‌های بازار"),
        ("deal", "مقایسهٔ پیشنهاد صراف با نرخ بازار"),
        ("watchlist", "دیده‌بان شخصی بازار"),
        ("radar", "ارزش‌گذاری طلا و سکه"),
        ("history", "تاریخچهٔ نرخ"),
        ("chart", "نمودار قیمت"),
        ("scan", "اسکن نوسان‌های بازار"),
        ("hunt", "پایش هم‌زمان نوسان دارایی‌ها"),
        ("alert", "هشدار حباب سکه"),
        ("scanalert", "تنظیم اعلان اسکنر"),
        ("scanalert_on", "روشن‌کردن اعلان اسکنر"),
        ("scanalert_off", "خاموش‌کردن اعلان اسکنر"),
        ("help", "راهنمای بات"),
        ("about", "دربارهٔ EcoHawk و ارتباط با سازنده"),
    )
]
PANEL_PREFIX = "radar:"
SCAN_ALERT_ACTIONS = {"scanalert:on": True, "scanalert:off": False}
CURRENCY_LABELS = {Currency.TOMAN: "تومان", Currency.IRR: "ریال", Currency.USD: "دلار"}
METAL_UNIT_LABELS = {Unit.GRAM: "گرم", Unit.COIN: "سکه", Unit.TROY_OUNCE: "اونس تروا"}
SUMMARY_GROUPS = {
    "ارزها": tuple(instrument for instrument, _, _ in CURRENCY_GROUPS["fiat"].values()),
    "تتر و بیت‌کوین": (Instrument.USDT_IRAN, Instrument.BTC_IRAN),
    "آلت‌کوین‌ها": tuple(instrument for instrument, _, _ in CURRENCY_GROUPS["altcoins"].values()),
    "طلا و سکه": (*RADAR_INSTRUMENTS, Instrument.XAU_SPOT),
}
HISTORY_ASSETS = {
    **{symbol: instrument for group in CURRENCY_GROUPS.values() for symbol, (instrument, _, _) in group.items()},
    "gold": Instrument.GOLD_18_IRAN,
    "coin": Instrument.IMAMI_COIN_IRAN,
    "xau": Instrument.XAU_SPOT,
}
SYMBOL_GROUPS = {symbol: group for group, (_, symbols) in MENU_GROUPS.items() for symbol in symbols}
ASSET_SYMBOLS = {instrument: symbol for symbol, instrument in HISTORY_ASSETS.items()}
HUNT_SHORTCUTS = ("btc", "usdt", "usd", "gold")
HELP_TEXT = (
    "🦅 <b>EcoHawk · راهنمای رادار</b>\n\n"
    "<b>قیمت بازار</b> نرخ ثبت‌شده برای هر گرم طلا یا هر عدد سکه است.\n\n"
    "<b>ارزش فلزی</b> برآورد ارزش طلای موجود در دارایی است.\n\n"
    "<b>اختلاف با ارزش فلزی</b> نشان می‌دهد بازار چقدر بالاتر یا پایین‌تر از این برآورد قیمت دارد. "
    "درصد اختلاف نسبت به ارزش فلزی محاسبه می‌شود.\n\n"
    "برای دیدن مبنای محاسبه و زمان ثبت نرخ‌ها، دارایی را باز کنید.\n\n"
    "خلاصهٔ آخرین نرخ‌ها با /summary\n"
    "تاریخچه با /history btc، نمودار با /chart btc و اسکن با /scan\n"
    "تنظیم اعلان اسکنر با /scanalert و پایش دارایی‌های دلخواه با /hunt"
)


def scan_alert_view(enabled: bool) -> tuple[str, InlineKeyboardMarkup]:
    status = "روشن" if enabled else "خاموش"
    button_label = "خاموش‌کردن اعلان" if enabled else "روشن‌کردن اعلان"
    action = "scanalert:off" if enabled else "scanalert:on"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=button_label, callback_data=action)]],
    )
    return f"اعلان اسکنر {status} است.", keyboard


@router.message(Command("scanalert", "scanalert_on", "scanalert_off"), F.chat.type == "private")
async def scan_alert_settings(message: Message, command: CommandObject) -> None:
    _, _, action = command.command.partition("_")
    argument = action or (command.args or "").strip().casefold()
    if argument in {"on", "off"}:
        enabled = argument == "on"
        await sync_to_async(configure_scan_alert)(message.chat.id, enabled)
    else:
        enabled = await sync_to_async(scan_alert_enabled)(message.chat.id)
    text, keyboard = scan_alert_view(enabled)
    await message.answer(text, reply_markup=keyboard)


@router.callback_query(F.data.in_(SCAN_ALERT_ACTIONS.keys()), F.message.chat.type == "private")
async def change_scan_alert(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer("برای باز کردن تنظیمات، /scanalert را بفرستید.", show_alert=True)
        return

    enabled = SCAN_ALERT_ACTIONS[callback.data]
    await sync_to_async(configure_scan_alert)(callback.message.chat.id, enabled)
    text, keyboard = scan_alert_view(enabled)
    await callback.answer()
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if not exc.message.lower().startswith("bad request: message is not modified"):
            raise


@router.message(Command("scan"))
async def scan_prices(message: Message) -> None:
    await message.answer(await scanner_text())


async def scanner_text() -> str:
    results = await sync_to_async(scan_market)(timezone.now())
    sections = ["🦅 اسکن تغییرات ساعتی EcoHawk"]
    for instrument, result in results.items():
        lines = [MARKET_NAMES[instrument]]
        if result.latest and result.latest.is_mock:
            lines.append("دادهٔ آزمایشی")
        if result.change is not None:
            start = result.previous.observed_at.astimezone(TEHRAN)
            end = result.latest.observed_at.astimezone(TEHRAN)
            lines.extend((f"تغییر اخیر {result.change:+.2f}٪", f"{start:%m-%d %H:%M} تا {end:%m-%d %H:%M} تهران"))
        if result.status == "insufficient":
            lines.append(f"تاریخچه کافی نیست ({result.baseline_count} از {MIN_BASELINE} تغییر ساعتی لازم).")
        elif result.status in ("unusual", "typical"):
            lines.append("تغییر غیرعادی" if result.status == "unusual" else "تغییر در محدودهٔ معمول")
            lines.append(f"میانهٔ تاریخی {result.typical:+.2f}٪ · حد فاصله از میانه {result.limit:.2f} واحد درصد")
        else:
            lines.append({
                "missing": "در هفتهٔ اخیر نرخ قابل‌بررسی ثبت نشده است.",
                "stale": "آخرین نرخ برای اسکن کهنه است.",
                "recent_gap": "نرخ مبنای نزدیک به یک ساعت قبل ثبت نشده است.",
            }[result.status])
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


@router.message(Command("chart"))
async def price_chart(message: Message, command: CommandObject) -> None:
    symbol = (command.args or "btc").strip().casefold()
    instrument = HISTORY_ASSETS.get(symbol)
    if instrument is None:
        await message.answer("نماد را بعد از /chart بنویس. نمونه /chart btc یا /chart gold")
        return
    await send_price_chart(message, symbol)


async def send_price_chart(message: Message, symbol: str, *, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    instrument = HISTORY_ASSETS[symbol]
    as_of = timezone.now()
    quotes = await sync_to_async(load_quote_series)(instrument, as_of=as_of)
    if not quotes:
        await message.answer(f"{MARKET_NAMES[instrument]} · نمودار ۲۴ ساعته —", reply_markup=reply_markup)
        return

    chart = await sync_to_async(render_price_chart)(quotes, symbol=symbol, as_of=as_of)
    latest = quotes[-1]
    timestamp = latest.observed_at.astimezone(TEHRAN)
    caption = (
        f"نمودار ۲۴ ساعت اخیر {MARKET_NAMES[instrument]}\n"
        f"{len(quotes)} نرخ ثبت‌شده · {latest.provider}\n"
        f"آخرین نرخ در {timestamp:%Y-%m-%d %H:%M} تهران"
    )
    if latest.is_mock:
        caption += "\nدادهٔ آزمایشی"
    await message.answer_photo(
        BufferedInputFile(chart, filename=f"{symbol}-24h.png"), caption=caption, reply_markup=reply_markup,
    )


@router.message(Command("history"))
async def price_history(message: Message, command: CommandObject) -> None:
    symbol = (command.args or "btc").strip().casefold()
    instrument = HISTORY_ASSETS.get(symbol)
    if instrument is None:
        await message.answer("نماد را بعد از /history بنویس. نمونه /history btc، /history usd، /history usdt یا /history gold")
        return

    history = await sync_to_async(load_quote_history)(instrument)
    lines = [f"تاریخچهٔ قیمت {MARKET_NAMES[instrument]}"]
    if history.is_mock:
        lines.append("دادهٔ آزمایشی")
    latest = history.latest
    if latest is None:
        lines.append("هنوز نرخی برای این دارایی ثبت نشده است.")
    else:
        currency = CURRENCY_LABELS[latest.currency]
        latest_time = latest.observed_at.astimezone(TEHRAN)
        price = format_quote_price(latest.price)
        lines.extend((f"آخرین نرخ برای یک واحد · {price} {currency}", f"{latest_time:%Y-%m-%d %H:%M} تهران · {latest.provider}"))
        if history.is_stale:
            lines.append("آخرین نرخ قدیمی است.")
        if history.baseline is None:
            lines.append("برای محاسبهٔ تغییر ۲۴ ساعته، نرخ مرجع کافی ثبت نشده است.")
        else:
            baseline_time = history.baseline.observed_at.astimezone(TEHRAN)
            lines.extend((f"تغییر حدود ۲۴ ساعت تا زمان آخرین نرخ · {history.change_percent:+.2f}٪", f"زمان نرخ مبنا · {baseline_time:%Y-%m-%d %H:%M} تهران"))
    await message.answer("\n".join(lines))


def format_quote_price(price: Decimal) -> str:
    formatted = format(price, ",f")
    return formatted.rstrip("0").rstrip(".") if "." in formatted else formatted


@router.message(Command("summary"))
async def market_summary(message: Message) -> None:
    as_of = timezone.now()
    is_mock, quotes = await sync_to_async(load_market_quotes)(as_of=as_of)
    header = "🦅 EcoHawk · خلاصهٔ بازار"
    if is_mock:
        header += "\n🧪 داده‌های آزمایشی"
    header += "\nآخرین نرخ برای یک واحد · زمان اعلام نرخ به وقت تهران"
    sections = [header]
    for title, instruments in SUMMARY_GROUPS.items():
        lines = [title]
        for instrument in instruments:
            name = MARKET_NAMES[instrument]
            quote = quotes.get(instrument)
            if quote is None:
                lines.append(f"{name} · ناموجود")
                continue
            timestamp = quote.observed_at.astimezone(TEHRAN)
            amount = quote_amount(quote)
            status = " · قدیمی" if quote_is_stale(quote, as_of=as_of) else ""
            source = f" · {quote.provider}" if instrument == Instrument.XAU_SPOT else ""
            lines.append(f"{name} · {amount} · {timestamp:%Y-%m-%d %H:%M}{source}{status}")
        sections.append("\n".join(lines))
    await message.answer("\n\n".join(sections))


@router.message(Command("alert"), F.chat.type == "private")
async def coin_alert(message: Message, command: CommandObject) -> None:
    argument = (command.args or "").strip()
    if not argument:
        alert = await sync_to_async(current_alert)(message.chat.id)
        status = f"آستانهٔ فعال {alert.threshold:.2f}٪ است." if alert and alert.enabled else "هشدار حباب سکه خاموش است."
        await message.answer(f"{status}\nتنظیم آستانه /alert 8\nخاموش‌کردن /alert off")
        return
    try:
        threshold = None if argument.casefold() == "off" else parse_threshold(argument)
    except ValueError:
        await message.answer("آستانه را به درصد و با حداکثر دو رقم اعشار وارد کن. نمونه /alert 8.5")
        return
    await sync_to_async(configure_alert)(message.chat.id, threshold)
    if threshold is None:
        await message.answer("هشدار حباب سکه خاموش شد.")
    else:
        await message.answer(f"آستانهٔ حباب سکه روی {threshold:.2f}٪ تنظیم شد. اولین نرخ معتبر مبنای مقایسه است.")


async def deliver_coin_alerts(bot: Bot) -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await sync_to_async(close_old_connections)()
            await sync_to_async(evaluate_alerts)()
            await sync_to_async(evaluate_scan_alerts)()
            while event := await sync_to_async(claim_notification)():
                marker = "دادهٔ آزمایشی\n" if event.alert.is_mock else ""
                time = event.detected_at.astimezone(TEHRAN)
                text = (
                    f"{marker}🔔 هشدار حباب سکهٔ امامی\n"
                    f"حباب {Decimal(event.premium):+.2f}٪ به آستانهٔ {event.threshold:.2f}٪ رسید یا از آن عبور کرد.\n"
                    f"{time:%Y-%m-%d %H:%M} تهران"
                )
                if not await send_alert(bot, event.pk, event.alert.chat_id, text, finish_notification):
                    break
            else:
                while event := await sync_to_async(claim_scan_notification)():
                    marker = "دادهٔ آزمایشی\n" if event.subscription.is_mock else ""
                    change = Decimal(event.change)
                    usual = Decimal(event.typical)
                    minutes = (event.end - event.start) // timedelta(minutes=1)
                    period = "یک ساعت" if minutes == 60 else f"{minutes} دقیقه"
                    if change:
                        direction = "بالا رفت" if change > 0 else "پایین آمد"
                        movement = f"{MARKET_NAMES[event.instrument]} در {period} {abs(change):.2f}٪ {direction}."
                    else:
                        movement = f"قیمت {MARKET_NAMES[event.instrument]} در {period} ثابت ماند."
                    heading = "🎯 هانت" if event.is_hunt else "🔔 اسکنر"
                    text = (
                        f"{marker}{heading} · نوسان غیرعادی\n\n{movement}\n"
                        f"تغییر معمول {usual:+.2f}٪ · حد تشخیص {Decimal(event.limit):.2f} واحد درصد فاصله از تغییر معمول"
                    )
                    symbol = ASSET_SYMBOLS[Instrument(event.instrument)]
                    buttons = [menu_button("دیدن نرخ و نمودار", f"open:{symbol}")]
                    if event.is_hunt:
                        buttons.append(menu_button("توقف هانت", f"hunt:stop:{symbol}", style="danger"))
                    keyboard = InlineKeyboardMarkup(inline_keyboard=[buttons])
                    if not await send_alert(
                        bot, event.pk, event.subscription.chat_id, text, finish_scan_notification, reply_markup=keyboard,
                    ):
                        break
        except DatabaseError:
            logger.warning("Alert worker could not access the database")


async def send_alert(
    bot: Bot, event_id: int, chat_id: int, text: str, finish, *, reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramRetryAfter as exc:
        await sync_to_async(finish)(event_id, CoinAlertEvent.Status.PENDING, retry_after=exc.retry_after)
        return False
    except TelegramAPIError:
        await sync_to_async(finish)(event_id, CoinAlertEvent.Status.FAILED)
        logger.warning("Alert delivery failed for event %s", event_id)
    else:
        await sync_to_async(finish)(event_id, CoinAlertEvent.Status.SENT)
    return True


@router.message(Command("radar"))
async def radar(message: Message) -> None:
    await message.answer(await panel_text("overview"), parse_mode=ParseMode.HTML, reply_markup=panel_keyboard("overview"))


class HuntInput(StatesGroup):
    asset = State()


def menu_button(label: str, view: str, *, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=f"home:{view}", style=style)


def menu_back(view: str) -> list[InlineKeyboardButton]:
    return [menu_button("‹ بازگشت", view)]


def quote_amount(quote: Quote) -> str:
    amount = f"{format_quote_price(quote.price)} {CURRENCY_LABELS[quote.currency]}"
    unit = METAL_UNIT_LABELS.get(quote.unit)
    return f"{amount} / {unit}" if unit else amount


def quote_change(change: Decimal) -> str:
    marker = "🟢 ↗" if change > 0 else "🔴 ↘" if change < 0 else "⚪"
    percentage = f"{change:+.2f}" if change else "0.00"
    return f"{marker} <b>{percentage}٪</b>"


def market_group_view(group: str) -> tuple[str, list[list[InlineKeyboardButton]]]:
    title, symbols = MENU_GROUPS[group]
    as_of = timezone.now()
    is_mock, quotes = load_market_quotes(as_of=as_of)
    rows = []
    for symbol in symbols:
        instrument = HISTORY_ASSETS[symbol]
        quote = quotes.get(instrument)
        amount = quote_amount(quote) if quote else "—"
        marker = "◷ " if quote and quote_is_stale(quote, as_of=as_of) else ""
        rows.append([menu_button(f"{MARKET_NAMES[instrument]}  ·  {marker}{amount}", f"asset:{symbol}")])
    return f"<b>{title}</b>" + ("\nدادهٔ آزمایشی" if is_mock else ""), [*rows, menu_back("market")]


async def menu_asset_view(
    symbol: str, *, chat_id: int | None, detail: bool = False,
) -> tuple[str, list[list[InlineKeyboardButton]]]:
    instrument = HISTORY_ASSETS[symbol]
    as_of = timezone.now()
    history = await sync_to_async(load_quote_history)(instrument, as_of=as_of)
    lines = [f"<b>{MARKET_NAMES[instrument]}</b>  ·  <code>{symbol.upper()}</code>"]
    if history.is_mock:
        lines.append("دادهٔ آزمایشی")
    quote = history.latest
    if quote is None:
        lines.append("\nقیمت · —")
    else:
        timestamp = quote.observed_at.astimezone(TEHRAN)
        time_label = "آخرین ثبت" if history.is_stale else "زمان نرخ"
        lines.append(f"\n<b>{quote_amount(quote)}</b>")
        change = history.change_percent
        if change is not None:
            period = "۲۴ساعته تا زمان ثبت" if history.is_stale else "۲۴ساعته"
            lines.append(f"{quote_change(change)} · تغییر {period}")
        lines.append(f"<i>{time_label} · {timestamp:%Y-%m-%d %H:%M} تهران</i>")
        if detail:
            lines.append(f"منبع نرخ · <code>{escape(quote.provider)}</code>")
        if detail and instrument in RADAR_INSTRUMENTS:
            snapshot = await sync_to_async(load_radar)(as_of=as_of)
            try:
                valuation = snapshot.value(instrument)
            except ValuationUnavailable:
                pass
            else:
                lines.extend((
                    f"\nارزش فلزی · <b>{format_quote_price(valuation.intrinsic_toman)}</b> تومان",
                    f"اختلاف با بازار · <code>{valuation.premium_percent:+.2f}٪</code>",
                ))
    if detail:
        return "\n".join(lines), [menu_back(f"asset:{symbol}")]
    actions = [menu_button("نمودار ۲۴ ساعت", f"chart:{symbol}")]
    if quote:
        actions.append(menu_button("جزئیات نرخ", f"detail:{symbol}"))
    rows = [actions]
    if chat_id is not None:
        watched = await sync_to_async(is_watched)(chat_id, instrument)
        watch_action = "remove" if watched else "add"
        watch_label = "★ حذف از دیده‌بان" if watched else "☆ افزودن به دیده‌بان"
        rows.append([
            InlineKeyboardButton(text=watch_label, callback_data=f"watch:{watch_action}:{symbol}"),
            InlineKeyboardButton(text="دیده‌بان من", callback_data="watch:open"),
        ])
        enabled = instrument in await sync_to_async(active_hunts)(chat_id)
        hunt_action = "remove" if enabled else "set"
        hunt_label = "خاموش‌کردن هانت این دارایی" if enabled else "🎯 روشن‌کردن هانت این دارایی"
        rows.append([menu_button(hunt_label, f"hunt:{hunt_action}:{symbol}", style="danger")])
    rows.append(menu_back(SYMBOL_GROUPS[symbol]))
    return "\n".join(lines), rows


async def render_menu(view: str, chat_id: int, *, private: bool) -> tuple[str, InlineKeyboardMarkup]:
    if view == "main":
        text = "<b>به EcoHawk خوش اومدی</b>\n\nقیمت‌های بازار رو دنبال کن و برای نوسان‌های مهم اعلان بگیر."
        rows = [
            [menu_button("بازار", "market", style="danger"), menu_button("تحلیل", "analysis")],
            [menu_button("🎯 هانت", "hunt", style="danger"), menu_button("اعلان‌ها", "alerts")],
            [menu_button("دربارهٔ EcoHawk", "about")],
        ]
        if private:
            rows.insert(1, [InlineKeyboardButton(text="◎ دیده‌بان من", callback_data="watch:open")])
            rows.insert(3, [menu_button("قیمت‌سنج معامله", "deal")])
    elif view == "market":
        text = "<b>بازار</b>\nیک بخش را انتخاب کن."
        groups = [menu_button(title, key) for key, (title, _) in MENU_GROUPS.items()]
        rows = [groups[:2], groups[2:4], [groups[4], menu_button("خلاصهٔ بازار", "summary")], menu_back("main")]
    elif view in MENU_GROUPS:
        text, rows = await sync_to_async(market_group_view)(view)
    elif view.startswith(("asset:", "detail:")):
        action, symbol = view.split(":", 1)
        text, rows = await menu_asset_view(symbol, chat_id=chat_id if private else None, detail=action == "detail")
    elif view == "analysis":
        text = "<b>تحلیل</b>\nنوسان بازار را اسکن کن یا برای نمودار، یک دارایی را باز کن."
        rows = [[menu_button("اسکن بازار", "scan", style="danger")], [menu_button("نرخ و نمودار", "market")], menu_back("main")]
    elif view == "scan":
        text = await scanner_text()
        rows = [menu_back("analysis")]
    elif view == "alerts":
        text = "<b>اعلان‌ها</b>"
        rows = [
            [menu_button("هشدار حباب سکه", "coin"), menu_button("اعلان اسکنر", "scanset")],
            [menu_button("🎯 هانت شخصی", "hunt", style="danger")],
            menu_back("main"),
        ]
    elif not private:
        text = "<b>تنظیم اعلان در چت خصوصی EcoHawk</b>"
        rows = [menu_back("main")]
    elif view == "hunt":
        targets = await sync_to_async(active_hunts)(chat_id)
        names = "، ".join(MARKET_NAMES[target] for target in targets)
        status = f"در حال پایش · <b>{names}</b>" if targets else "دارایی‌های دلخواهت را برای پایش انتخاب کن."
        text = f"<b>🎯 هانت</b>\n\nبرای نوسان غیرعادی هر دارایی جداگانه پیام می‌دم.\n\n{status}"
        shortcuts = [
            menu_button(
                f"{'✓ ' if HISTORY_ASSETS[symbol] in targets else ''}{MARKET_NAMES[HISTORY_ASSETS[symbol]]}",
                f"hunt:{'remove' if HISTORY_ASSETS[symbol] in targets else 'set'}:{symbol}",
            )
            for symbol in HUNT_SHORTCUTS
        ]
        rows = [
            shortcuts[:2], shortcuts[2:],
            [menu_button("جست‌وجوی دارایی", "hunt:pick", style="danger"),
             InlineKeyboardButton(text="دیده‌بان من", callback_data="watch:open")],
        ]
        if targets:
            rows.append([menu_button("خاموش‌کردن همهٔ هانت‌ها", "hunt:off")])
        rows.append(menu_back("main"))
    elif view == "hunt:pick":
        text = "<b>🎯 جست‌وجوی دارایی</b>\nاسم یا نماد دارایی را بفرست، مثل بیت‌کوین، تتر یا <code>ETH</code>."
        rows = [menu_back("hunt")]
    elif view == "coin":
        alert = await sync_to_async(current_alert)(chat_id)
        status = f"آستانهٔ فعال · <b>{alert.threshold:.2f}٪</b>" if alert and alert.enabled else "هشدار خاموش است."
        text = f"<b>هشدار حباب سکه</b>\n\n{status}\nبرای آستانهٔ دلخواه، فرمانی مثل <code>/alert 5</code> بفرست."
        rows = [[menu_button("آستانهٔ ۸٪", "coin:on"), menu_button("خاموش", "coin:off", style="danger")], menu_back("alerts")]
    else:
        enabled = await sync_to_async(scan_alert_enabled)(chat_id)
        status = "روشن" if enabled else "خاموش"
        text = f"<b>اعلان اسکنر</b>\nبیت‌کوین، تتر و دلار بازار آزاد\nوضعیت · {status}"
        button = menu_button("خاموش‌کردن", "scanset:off", style="danger") if enabled else menu_button("روشن‌کردن", "scanset:on")
        rows = [[button], menu_back("alerts")]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("start"))
async def start_menu(message: Message, state: FSMContext | None = None) -> None:
    if state:
        await state.clear()
    private = message.chat.type == "private"
    if private and message.from_user is not None:
        await TelegramUser.objects.aupdate_or_create(
            telegram_user_id=message.from_user.id,
            is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock",
            defaults={"username": message.from_user.username or ""},
        )
    text, keyboard = await render_menu("main", message.chat.id, private=private)
    await message.answer_photo(FSInputFile(WELCOME_IMAGE), caption=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


def watchlist_view(chat_id: int, page_number: int) -> tuple[str, InlineKeyboardMarkup]:
    page = Paginator(watchlist_instruments(chat_id), per_page=6).get_page(page_number)
    targets = active_hunts(chat_id)
    as_of = timezone.now()
    header = "<b>◎ دیده‌بان من</b>"
    if settings.ECOHAWK_RADAR_SOURCE == "mock":
        header += "\nدادهٔ آزمایشی"
    if page.object_list:
        header += "\nتغییر ۲۴ساعته تا زمان آخرین نرخ"
    else:
        header += "\nاز صفحهٔ هر دارایی «☆ افزودن به دیده‌بان» را بزن."
    sections = [header]
    rows = []
    for instrument in page:
        history = load_quote_history(instrument, as_of=as_of)
        name = MARKET_NAMES[instrument]
        hunting = instrument in targets
        badge = "🎯 " if hunting else ""
        lines = [f"{badge}<b>{name}</b>"]
        quote = history.latest
        if quote is None:
            lines.append("قیمت · —")
        else:
            amount = f"<b>{quote_amount(quote)}</b>"
            if history.change_percent is not None:
                amount += f" · {quote_change(history.change_percent)}"
            timestamp = quote.observed_at.astimezone(TEHRAN)
            time_label = "آخرین ثبت" if history.is_stale else "زمان نرخ"
            lines.extend((amount, f"<i>{time_label} · {timestamp:%m-%d %H:%M} تهران</i>"))
        sections.append("\n".join(lines))
        symbol = ASSET_SYMBOLS[instrument]
        hunt_action = "off" if hunting else "on"
        hunt_label = "خاموش‌کردن هانت" if hunting else "روشن‌کردن هانت"
        rows.append([
            menu_button(f"{badge}{name}", f"open:{symbol}"),
            InlineKeyboardButton(text=hunt_label, callback_data=f"watch:hunt:{hunt_action}:{symbol}:{page.number}"),
        ])
    if page.paginator.num_pages > 1:
        sections.append(f"صفحهٔ {page.number} از {page.paginator.num_pages}")
        pages = []
        if page.has_previous():
            pages.append(InlineKeyboardButton(text="‹ قبلی", callback_data=f"watch:page:{page.previous_page_number()}"))
        if page.has_next():
            pages.append(InlineKeyboardButton(text="بعدی ›", callback_data=f"watch:page:{page.next_page_number()}"))
        rows.append(pages)
    rows.append([
        InlineKeyboardButton(text="‹ منوی اصلی", callback_data="watch:exit"),
        InlineKeyboardButton(text="بازار", callback_data="watch:market"),
        InlineKeyboardButton(text="↻ تازه‌سازی", callback_data=f"watch:page:{page.number}"),
    ])
    return "\n\n".join(sections), InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("watchlist"), F.chat.type == "private")
async def watchlist_command(message: Message) -> None:
    text, keyboard = await sync_to_async(watchlist_view)(message.chat.id, 1)
    await message.answer_photo(FSInputFile(WATCHLIST_IMAGE), caption=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


@router.callback_query(F.data.startswith("watch:"), F.message.chat.type == "private")
async def navigate_watchlist(callback: CallbackQuery, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer("برای باز کردن دیده‌بان، /watchlist را بفرست.", show_alert=True)
        return
    action, _, value = callback.data.removeprefix("watch:").partition(":")
    chat_id = message.chat.id
    await state.clear()
    if action in ("add", "remove") and value in HISTORY_ASSETS:
        enabled = action == "add"
        await sync_to_async(set_watched)(chat_id, HISTORY_ASSETS[value], enabled)
        await callback.answer("به دیده‌بان اضافه شد" if enabled else "از دیده‌بان برداشته شد")
        text, keyboard = await render_menu(f"asset:{value}", chat_id, private=True)
        await edit_menu_message(message, text, keyboard)
        return
    if action == "hunt":
        requested, _, target = value.partition(":")
        symbol, _, page = target.partition(":")
        if requested not in ("on", "off") or symbol not in HISTORY_ASSETS or not (
            len(page) <= 2 and page.isascii() and page.isdecimal()
        ):
            await callback.answer()
            return
        enabled = requested == "on"
        instrument = HISTORY_ASSETS[symbol]
        await sync_to_async(configure_hunt)(chat_id, instrument, enabled=enabled)
        status = "روشن شد" if enabled else "خاموش شد"
        await callback.answer(f"هانت {MARKET_NAMES[instrument]} {status}")
        text, keyboard = await sync_to_async(watchlist_view)(chat_id, int(page))
        await edit_menu_message(message, text, keyboard)
        return
    await callback.answer()
    if action in ("exit", "market"):
        view = "main" if action == "exit" else "market"
        text, keyboard = await render_menu(view, chat_id, private=True)
        await edit_menu_message(message, text, keyboard, cover=WELCOME_IMAGE)
    elif action == "open":
        text, keyboard = await sync_to_async(watchlist_view)(chat_id, 1)
        await edit_menu_message(message, text, keyboard, cover=WATCHLIST_IMAGE)
    elif action == "page" and len(value) <= 2 and value.isascii() and value.isdecimal():
        text, keyboard = await sync_to_async(watchlist_view)(chat_id, int(value))
        await edit_menu_message(message, text, keyboard)


@router.message(Command("about"))
async def about_bot(message: Message) -> None:
    text = "\n".join(("<b>EcoHawk</b>", TAGLINE, "", *SLOGANS))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="ارتباط با سازنده · GitHub", url=CREATOR_URL)],
        menu_back("main"),
    ])
    await message.answer_photo(FSInputFile(ABOUT_IMAGE), caption=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


def hunt_symbol(label: str) -> str | None:
    def normalize(value: str) -> str:
        return "".join(character for character in value.casefold().replace("ي", "ی").replace("ك", "ک") if character.isalnum())

    key = normalize(label)
    aliases = {"دلار": "usd", "طلا": "gold", "سکه": "coin", "اونس": "xau"}
    for symbol, instrument in HISTORY_ASSETS.items():
        if key in (symbol, normalize(MARKET_NAMES[instrument])):
            return symbol
    return aliases.get(key)


async def send_hunt_menu(message: Message) -> None:
    text, keyboard = await render_menu("hunt", message.chat.id, private=True)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


@router.message(Command("hunt"), F.chat.type == "private")
async def hunt_command(message: Message, command: CommandObject, state: FSMContext) -> None:
    argument = (command.args or "").strip()
    arguments = argument.split(maxsplit=1)
    if arguments:
        if arguments[0].casefold() != "off":
            await save_hunt_input(message, argument, state)
            return
        instrument = None
        if len(arguments) == 2:
            instrument = HISTORY_ASSETS.get(hunt_symbol(arguments[1]))
            if instrument is None:
                await message.answer("نام یا نماد دارایی را بعد از off بفرست، مثل /hunt off btc.")
                return
        await sync_to_async(configure_hunt)(message.chat.id, instrument, enabled=False)
    await state.clear()
    await send_hunt_menu(message)


@router.message(HuntInput.asset, F.chat.type == "private", F.text, ~F.text.startswith("/"), ~F.forward_origin)
async def hunt_input(message: Message, state: FSMContext) -> None:
    await save_hunt_input(message, message.text, state)


async def save_hunt_input(message: Message, argument: str, state: FSMContext) -> None:
    symbol = hunt_symbol(argument)
    if symbol is None:
        await state.set_state(HuntInput.asset)
        await message.answer(
            "اسم یا نماد یکی از دارایی‌های بازار را بفرست، مثل بیت‌کوین، تتر، ETH یا دلار.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[menu_back("hunt")]),
        )
        return
    await sync_to_async(configure_hunt)(message.chat.id, HISTORY_ASSETS[symbol])
    await state.clear()
    await send_hunt_menu(message)


@router.callback_query(F.data.startswith("home:"))
async def navigate_home(callback: CallbackQuery, state: FSMContext) -> None:
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer("برای باز کردن منو، /start را بفرست.", show_alert=True)
        return

    view = callback.data.removeprefix("home:")
    action, _, target = view.partition(":")
    private = message.chat.type == "private"
    await callback.answer()
    if view == "hunt:pick" and private:
        await state.set_state(HuntInput.asset)
    else:
        await state.clear()
    if view == "summary":
        await market_summary(message)
        return
    if view == "about":
        await about_bot(message)
        return
    if view == "deal" and private:
        await check_offer(message, "", state)
        return
    if action == "open" and target in HISTORY_ASSETS:
        text, keyboard = await render_menu(f"asset:{target}", message.chat.id, private=private)
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        return
    if action == "chart" and target in HISTORY_ASSETS:
        await send_price_chart(message, target)
        return
    hunt_action, _, symbol = target.partition(":")
    if action == "hunt" and hunt_action in ("set", "remove") and private:
        instrument = HISTORY_ASSETS.get(symbol)
        if instrument is not None:
            await sync_to_async(configure_hunt)(message.chat.id, instrument, enabled=hunt_action == "set")
        view = "hunt"
    elif view == "hunt:off" and private:
        await sync_to_async(configure_hunt)(message.chat.id, None)
        view = "hunt"
    elif action == "hunt" and hunt_action == "stop" and private:
        instrument = HISTORY_ASSETS.get(symbol)
        if instrument is not None:
            await sync_to_async(configure_hunt)(message.chat.id, instrument, enabled=False)
            await send_hunt_menu(message)
        return
    elif action == "coin" and target in {"on", "off"} and private:
        await sync_to_async(configure_alert)(message.chat.id, Decimal("8") if target == "on" else None)
        view = "coin"
    elif action == "scanset" and target in {"on", "off"} and private:
        await sync_to_async(configure_scan_alert)(message.chat.id, target == "on")
        view = "scanset"
    elif view not in ("main", "market", "analysis", "scan", "alerts", "hunt", "hunt:pick", "coin", "scanset", *MENU_GROUPS):
        if action not in ("asset", "detail") or target not in HISTORY_ASSETS:
            return

    text, keyboard = await render_menu(view, message.chat.id, private=private)
    await edit_menu_message(message, text, keyboard)


async def edit_menu_message(
    message: Message, text: str, keyboard: InlineKeyboardMarkup, *, cover: Path | None = None,
) -> None:
    try:
        if cover is not None:
            media = FSInputFile(cover)
            if message.photo:
                await message.edit_media(
                    InputMediaPhoto(media=media, caption=text, parse_mode=ParseMode.HTML), reply_markup=keyboard,
                )
            else:
                await message.answer_photo(media, caption=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        elif message.photo:
            await message.edit_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        else:
            await message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if not exc.message.lower().startswith("bad request: message is not modified"):
            raise


@router.message(Command("help"))
async def radar_help(message: Message) -> None:
    await message.answer(HELP_TEXT, parse_mode=ParseMode.HTML, reply_markup=panel_keyboard("help"))


@router.callback_query(F.data.startswith(PANEL_PREFIX))
async def navigate_panel(callback: CallbackQuery) -> None:
    view = callback.data.removeprefix(PANEL_PREFIX)
    if not isinstance(callback.message, Message) or view not in ("overview", "help", "crypto", *ASSET_VIEWS):
        await callback.answer("برای باز کردن پنل، /radar را بفرستید.", show_alert=True)
        return

    await callback.answer()
    try:
        await callback.message.edit_text(
            await panel_text(view), parse_mode=ParseMode.HTML, reply_markup=panel_keyboard(view)
        )
    except TelegramBadRequest as exc:
        if not exc.message.lower().startswith("bad request: message is not modified"):
            raise


def panel_keyboard(view: str) -> InlineKeyboardMarkup:
    def button(label: str, target: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data=f"{PANEL_PREFIX}{target}")

    if view == "overview":
        rows = [
            [button("طلای ۱۸ عیار", "gold"), button("سکهٔ امامی", "coin")],
            [button("تتر و رمزارزها", "crypto")],
            [button("↻ بازخوانی", "overview"), button("راهنما", "help")],
        ]
    elif view == "help":
        rows = [[button("بازگشت به رادار", "overview")]]
    else:
        rows = [[button("بازگشت به رادار", "overview"), button("↻ بازخوانی", view)]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def panel_text(view: str) -> str:
    if view == "help":
        return HELP_TEXT
    if view == "crypto":
        return await sync_to_async(crypto_text)()

    snapshot = await sync_to_async(load_radar)()
    instrument = ASSET_VIEWS.get(view)
    title = MARKET_NAMES[instrument] if instrument is not None else "رادار بازار"
    header = f"🦅 <b>EcoHawk · {title}</b>"
    if snapshot.is_mock:
        header += "\n🧪 <b>داده‌های آزمایشی</b>"

    instruments = (instrument,) if instrument is not None else RADAR_INSTRUMENTS
    sections = [header]
    sections.extend(format_asset(snapshot, asset, detail=instrument is not None) for asset in instruments)
    return "\n\n".join(sections)


def crypto_text() -> str:
    as_of = timezone.now()
    is_mock, quotes = load_crypto_quotes(as_of=as_of)
    header = "🦅 <b>EcoHawk · تتر و رمزارزها</b>"
    if is_mock:
        header += "\n🧪 <b>داده‌های آزمایشی</b>"
    header += "\nآخرین نرخ ثبت‌شده برای یک واحد · تومان"
    sections = [header]
    for symbol, (instrument, _, name) in CRYPTO_MARKETS.items():
        label = f"<b>{name}</b> · <code>{symbol.upper()}</code>"
        quote = quotes.get(instrument)
        if quote is None:
            sections.append(f"{label}\nقیمت · —")
            continue
        timestamp = quote.observed_at.astimezone(TEHRAN)
        price = format_quote_price(quote.price)
        status = " · نرخ قدیمی" if quote_is_stale(quote, as_of=as_of) else ""
        sections.append(
            f"{label}\n<b>{price}</b>{status}\n"
            f"<code>{timestamp:%Y-%m-%d %H:%M}</code> تهران · <code>{escape(quote.provider)}</code>"
        )
    return "\n\n".join(sections)


def format_asset(snapshot: RadarSnapshot, instrument: Instrument, *, detail: bool) -> str:
    lines = [] if detail else [f"<b>{MARKET_NAMES[instrument]}</b>"]
    try:
        valuation = snapshot.value(instrument)
    except ValuationUnavailable:
        quote = snapshot.quotes.get(instrument)
        if quote is None:
            lines.append("قیمت بازار · —")
        else:
            currency = CURRENCY_LABELS[quote.currency]
            timestamp = quote.observed_at.astimezone(TEHRAN)
            lines.extend((
                f"آخرین نرخ ثبت‌شده · <code>{quote.price:,.0f}</code> {currency}",
                f"<code>{timestamp:%Y-%m-%d %H:%M}</code> تهران · <code>{escape(quote.provider)}</code>",
            ))
        return "\n".join(lines)

    lines.append(format_valuation(valuation, detail=detail))
    return "\n".join(lines)


def format_valuation(valuation: Valuation, *, detail: bool) -> str:
    unit = "گرم" if valuation.instrument == Instrument.GOLD_18_IRAN else "سکه"
    lines = [
        f"قیمت بازار · <b>{valuation.market_toman:,.0f}</b> تومان / {unit}",
        f"ارزش فلزی · <b>{valuation.intrinsic_toman:,.0f}</b> تومان / {unit}",
        f"اختلاف · <code>{valuation.premium_percent:+.2f}٪</code>",
    ]
    if detail:
        lines[-1] += f" · <code>{valuation.premium_toman:+,.0f}</code> تومان / {unit}"
    if valuation.basis == ValuationBasis.LOCAL_CURRENCY_OUNCE:
        lines.append("<i>مبنا · قیمت اونس به تومان</i>")
    elif detail:
        lines.append("<i>مبنا · قیمت دلاری اونس و نرخ دلار بازار آزاد</i>")

    if detail:
        lines.append("\n<b>زمان ثبت نرخ‌ها · تهران</b>")
        for quote in valuation.quotes:
            timestamp = quote.observed_at.astimezone(TEHRAN)
            lines.append(
                f"{MARKET_NAMES[quote.instrument]}\n"
                f"<code>{timestamp:%Y-%m-%d %H:%M}</code> · <code>{escape(quote.provider)}</code>"
            )
    else:
        market_quote = next(quote for quote in valuation.quotes if quote.instrument == valuation.instrument)
        timestamp = market_quote.observed_at.astimezone(TEHRAN)
        lines.append(f"<code>{timestamp:%Y-%m-%d %H:%M}</code> تهران · <code>{escape(market_quote.provider)}</code>")
    return "\n".join(lines)
from .models import CoinAlertEvent
