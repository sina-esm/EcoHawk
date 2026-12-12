"""Parse bounded Telegram price requests and compute like-for-like totals."""

import re
from dataclasses import dataclass
from decimal import Decimal, localcontext

from ecohawk.valuation import Currency, Instrument

from .currency_catalog import CURRENCY_GROUPS
from .services import MARKET_NAMES


ASSETS = {
    **{symbol: instrument for group in CURRENCY_GROUPS.values() for symbol, (instrument, _, _) in group.items()},
    "gold": Instrument.GOLD_18_IRAN, "coin": Instrument.IMAMI_COIN_IRAN, "xau": Instrument.XAU_SPOT,
}
DEFAULT_SYMBOLS = ("usd", "usdt", "gold")
ALIASES = {
    **ASSETS, **{name: instrument for instrument, name in MARKET_NAMES.items()},
    "دلار": ASSETS["usd"], "طلا": ASSETS["gold"], "سکه": ASSETS["coin"], "اونس": ASSETS["xau"],
    "گرم طلا": ASSETS["gold"], "گرم طلای 18 عیار": ASSETS["gold"],
}
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩يكى٫٬‌", "01234567890123456789یکی., ")
NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3}){1,5}|[0-9]{1,18})(?:\.[0-9]{1,10})?"
SCALE = r"(?:هزار|میلیون)"
MONEY = rf"{NUMBER}(?:\s*{SCALE})?"
DENOMINATION = "تومان|تومن|ریال|toman|irr"
OFFER = re.compile(
    rf"(?P<quantity>{NUMBER})\s*(?P<asset>.+?)\s*[,،:]*\s*"
    rf"(?:دونه\s*ای|دانه\s*ای|واحدی|قیمت\s*واحد|نرخ|هر\s*(?P<price_asset>واحد|تتر|دلار|گرم)?|[@×x])\s*[:=]?\s*"
    rf"(?P<price>{MONEY})\s*(?P<currency>{DENOMINATION})?\s*"
    rf"(?:[,،؛+]*\s*(?:کارمزد(?:\s*کل)?|fee)\s*[:=]?\s*(?P<fee>{MONEY})\s*(?P<fee_currency>{DENOMINATION})?)?\s*[.]?",
)


def normalize(text: str) -> str:
    return " ".join(text.casefold().translate(DIGITS).split())


def lookup_asset(text: str) -> Instrument | None:
    key = normalize(text).replace("-", "").replace(" ", "")
    return next((instrument for name, instrument in ALIASES.items()
                 if normalize(name).replace("-", "").replace(" ", "") == key), None)


def parse_quantity_request(text: str) -> tuple[Instrument | None, Decimal]:
    text = normalize(text)
    match = re.fullmatch(rf"({NUMBER})\s*(.+)", text)
    if match:
        amount = _number(match[1])
        return (lookup_asset(match[2]), amount) if amount > 0 else (None, amount)
    return lookup_asset(text), Decimal("1")


def _number(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def _money(text: str) -> Decimal:
    for suffix, factor in (("هزار", 1000), ("میلیون", 1000000)):
        if text.endswith(suffix):
            with localcontext() as context:
                context.prec = 40
                return _number(text.removesuffix(suffix).strip()) * factor
    return _number(text)


def _currency(text: str | None) -> Currency | None:
    if text is None:
        return None
    return Currency.IRR if text in ("ریال", "irr") else Currency.TOMAN


@dataclass(frozen=True)
class PriceOffer:
    instrument: Instrument
    quantity: Decimal
    unit_price: Decimal
    fee: Decimal
    currency: Currency | None
    fee_currency: Currency | None

    def total_toman(self, currency: Currency) -> Decimal:
        with localcontext() as context:
            context.prec = 70
            return self.quantity * in_toman(self.unit_price, self.currency or currency) + in_toman(
                self.fee, self.fee_currency or self.currency or currency,
            )


def in_toman(amount: Decimal, currency: Currency) -> Decimal:
    if currency == Currency.IRR:
        return amount / 10
    if currency == Currency.TOMAN:
        return amount
    raise ValueError("A local quote is required")


def parse_price_offer(text: str) -> PriceOffer | None:
    if len(text) > 256:
        return None
    match = OFFER.fullmatch(normalize(text))
    if match is None:
        return None
    instrument = lookup_asset(match["asset"])
    if instrument not in {ASSETS[symbol] for symbol in DEFAULT_SYMBOLS}:
        return None
    price_asset = match["price_asset"]
    if price_asset not in (None, "واحد") and lookup_asset("طلا" if price_asset == "گرم" else price_asset) != instrument:
        return None
    quantity = _number(match["quantity"])
    price = _money(match["price"])
    if quantity <= 0 or price <= 0:
        return None
    return PriceOffer(
        instrument, quantity, price, _money(match["fee"]) if match["fee"] else Decimal(0),
        _currency(match["currency"]), _currency(match["fee_currency"]),
    )
