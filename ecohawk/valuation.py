"""Deterministic metal valuations from timestamped, indicative quotes."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import StrEnum


TROY_OUNCE_GRAMS = Decimal("31.1034768")
FORMULA_VERSION = "1"


class Instrument(StrEnum):
    XAU_SPOT = "xau_spot"
    USD_FREE_MARKET = "usd_free_market"
    GOLD_18_IRAN = "gold_18_iran"
    IMAMI_COIN_IRAN = "imami_coin_iran"
    EUR_FREE_MARKET = "eur_free_market"
    AED_FREE_MARKET = "aed_free_market"
    GBP_FREE_MARKET = "gbp_free_market"
    TRY_FREE_MARKET = "try_free_market"
    CNY_FREE_MARKET = "cny_free_market"
    CAD_FREE_MARKET = "cad_free_market"
    IQD_FREE_MARKET = "iqd_free_market"
    USDT_IRAN = "usdt_iran"
    BTC_IRAN = "btc_iran"
    ETH_IRAN = "eth_iran"
    BNB_IRAN = "bnb_iran"
    XRP_IRAN = "xrp_iran"
    LTC_IRAN = "ltc_iran"


class Currency(StrEnum):
    USD = "USD"
    IRR = "IRR"
    TOMAN = "toman"


class Unit(StrEnum):
    TROY_OUNCE = "troy_ounce"
    USD = "USD"
    GRAM = "gram"
    COIN = "coin"
    EUR = "EUR"
    AED = "AED"
    GBP = "GBP"
    TRY = "TRY"
    CNY = "CNY"
    CAD = "CAD"
    IQD = "IQD"
    USDT = "USDT"
    BTC = "BTC"
    ETH = "ETH"
    BNB = "BNB"
    XRP = "XRP"
    LTC = "LTC"


class QuoteKind(StrEnum):
    INDICATIVE = "indicative"
    BID = "bid"
    ASK = "ask"


class ValuationBasis(StrEnum):
    USD_OUNCE_WITH_FX = "usd_ounce_with_fx"
    LOCAL_CURRENCY_OUNCE = "local_currency_ounce"


class ValuationUnavailable(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _require_positive_decimal(value: Decimal, field: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{field} must be a positive, finite Decimal")


@dataclass(frozen=True, slots=True)
class Quote:
    instrument: Instrument
    price: Decimal
    currency: Currency
    unit: Unit
    kind: QuoteKind
    provider: str
    observed_at: datetime
    retrieved_at: datetime
    is_mock: bool

    def __post_init__(self) -> None:
        _require_positive_decimal(self.price, "Quote price")
        if not self.provider.strip():
            raise ValueError("A quote requires a provider")
        observed_at = _utc(self.observed_at)
        retrieved_at = _utc(self.retrieved_at)
        if observed_at > retrieved_at:
            raise ValueError("Observation time cannot follow retrieval time")
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "retrieved_at", retrieved_at)


@dataclass(frozen=True, slots=True)
class CoinSpec:
    weight_grams: Decimal
    fineness: Decimal
    reference: str
    is_mock: bool

    def __post_init__(self) -> None:
        _require_positive_decimal(self.weight_grams, "Coin weight")
        _require_positive_decimal(self.fineness, "Coin fineness")
        if self.fineness > 1:
            raise ValueError("Coin fineness must be a fraction at most 1")
        if not self.reference.strip():
            raise ValueError("Coin specifications require a reference")


@dataclass(frozen=True, slots=True)
class ValuationPolicy:
    max_age: timedelta
    max_skew: timedelta

    def __post_init__(self) -> None:
        if self.max_age <= timedelta() or self.max_skew < timedelta():
            raise ValueError("Maximum age must be positive and maximum skew nonnegative")


@dataclass(frozen=True, slots=True)
class Valuation:
    instrument: Instrument
    unit: Unit
    intrinsic_toman: Decimal
    market_toman: Decimal
    premium_toman: Decimal
    premium_percent: Decimal
    as_of: datetime
    is_mock: bool
    quotes: tuple[Quote, ...]
    coin_spec: CoinSpec | None
    formula_version: str = FORMULA_VERSION
    basis: ValuationBasis = ValuationBasis.USD_OUNCE_WITH_FX


def value_gold_18(
    ounce: Quote,
    usd: Quote | None,
    local_gold: Quote,
    *,
    as_of: datetime,
    policy: ValuationPolicy,
) -> Valuation:
    _require_quote(local_gold, Instrument.GOLD_18_IRAN, Unit.GRAM, _LOCAL_CURRENCIES)
    return _value(ounce, usd, local_gold, as_of=as_of, policy=policy)


def value_imami_coin(
    ounce: Quote,
    usd: Quote | None,
    local_coin: Quote,
    coin_spec: CoinSpec,
    *,
    as_of: datetime,
    policy: ValuationPolicy,
) -> Valuation:
    _require_quote(local_coin, Instrument.IMAMI_COIN_IRAN, Unit.COIN, _LOCAL_CURRENCIES)
    if coin_spec.is_mock != local_coin.is_mock:
        raise ValueError("Coin specification and prices must both be mock or both be live")
    return _value(ounce, usd, local_coin, as_of=as_of, policy=policy, coin_spec=coin_spec)


_LOCAL_CURRENCIES = (Currency.TOMAN, Currency.IRR)


def _require_quote(
    quote: Quote, instrument: Instrument, unit: Unit, currencies: tuple[Currency, ...]
) -> None:
    if quote.instrument != instrument or quote.unit != unit or quote.currency not in currencies:
        allowed = ", ".join(currencies)
        raise ValueError(f"Expected a {instrument} quote in {allowed} per {unit}")
    if quote.kind != QuoteKind.INDICATIVE:
        raise ValueError(f"Expected an indicative quote for {instrument}")


def _toman_price(quote: Quote) -> Decimal:
    return quote.price / 10 if quote.currency == Currency.IRR else quote.price


def _value(
    ounce: Quote,
    usd: Quote | None,
    local: Quote,
    *,
    as_of: datetime,
    policy: ValuationPolicy,
    coin_spec: CoinSpec | None = None,
) -> Valuation:
    _require_quote(ounce, Instrument.XAU_SPOT, Unit.TROY_OUNCE, (Currency.USD, *_LOCAL_CURRENCIES))
    if ounce.currency == Currency.USD:
        if usd is None:
            raise ValueError("An ounce quoted in USD requires the free-market exchange rate")
        _require_quote(usd, Instrument.USD_FREE_MARKET, Unit.USD, _LOCAL_CURRENCIES)
        quotes = (ounce, usd, local)
        basis = ValuationBasis.USD_OUNCE_WITH_FX
    else:
        if usd is not None:
            raise ValueError("A local-currency ounce cannot be converted with a USD exchange rate")
        quotes = (ounce, local)
        basis = ValuationBasis.LOCAL_CURRENCY_OUNCE

    as_of = _utc(as_of)
    for quote in quotes:
        if quote.is_mock != local.is_mock:
            raise ValueError("Valuation cannot mix mock and live quotes")
        if quote.retrieved_at > as_of:
            raise ValuationUnavailable("unavailable_quotes", f"Quote for {quote.instrument} was not available at valuation time")
        if as_of - quote.observed_at > policy.max_age:
            raise ValuationUnavailable("stale_quotes", f"Quote for {quote.instrument} is stale")

    observed_times = [quote.observed_at for quote in quotes]
    if max(observed_times) - min(observed_times) > policy.max_skew:
        raise ValuationUnavailable("unsynchronized_quotes", "Quote timestamps are too far apart")

    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        ounce_toman = _toman_price(ounce) if usd is None else ounce.price * _toman_price(usd)
        pure_gold_per_gram = ounce_toman / TROY_OUNCE_GRAMS
        if coin_spec is None:
            intrinsic = pure_gold_per_gram * Decimal("0.75")
        else:
            intrinsic = pure_gold_per_gram * coin_spec.weight_grams * coin_spec.fineness
        market = _toman_price(local)
        premium = market - intrinsic
        premium_percent = premium / intrinsic * 100

    return Valuation(
        instrument=local.instrument,
        unit=local.unit,
        intrinsic_toman=intrinsic,
        market_toman=market,
        premium_toman=premium,
        premium_percent=premium_percent,
        as_of=as_of,
        is_mock=local.is_mock,
        quotes=quotes,
        coin_spec=coin_spec,
        basis=basis,
    )
