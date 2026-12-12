"""Run the valuation core with explicit mock prices and specifications."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from .valuation import (
    CoinSpec,
    Currency,
    Instrument,
    Quote,
    QuoteKind,
    Unit,
    Valuation,
    ValuationPolicy,
    value_gold_18,
    value_imami_coin,
)


DEMO_PROVIDER = "mock-demo"
DEMO_POLICY = ValuationPolicy(max_age=timedelta(minutes=5), max_skew=timedelta(minutes=2))
DEMO_COIN_SPEC = CoinSpec(Decimal("8"), Decimal("0.875"), "fictional demo specification v1", is_mock=True)


def demo_quotes(as_of: datetime) -> tuple[Quote, Quote, Quote, Quote]:
    def mock_quote(instrument: Instrument, price: str, currency: Currency, unit: Unit) -> Quote:
        return Quote(
            instrument=instrument,
            price=Decimal(price),
            currency=currency,
            unit=unit,
            kind=QuoteKind.INDICATIVE,
            provider=DEMO_PROVIDER,
            observed_at=as_of,
            retrieved_at=as_of,
            is_mock=True,
        )

    return (
        mock_quote(Instrument.XAU_SPOT, "3110.34768", Currency.USD, Unit.TROY_OUNCE),
        mock_quote(Instrument.USD_FREE_MARKET, "80000", Currency.TOMAN, Unit.USD),
        mock_quote(Instrument.GOLD_18_IRAN, "6300000", Currency.TOMAN, Unit.GRAM),
        mock_quote(Instrument.IMAMI_COIN_IRAN, "61600000", Currency.TOMAN, Unit.COIN),
    )


def main() -> None:
    as_of = datetime.now(UTC)
    ounce, usd, gold, coin = demo_quotes(as_of)
    print("DEMO ONLY - mock quotes and fictional coin specifications")
    _print_valuation(value_gold_18(ounce, usd, gold, as_of=as_of, policy=DEMO_POLICY))
    _print_valuation(value_imami_coin(ounce, usd, coin, DEMO_COIN_SPEC, as_of=as_of, policy=DEMO_POLICY))


def _print_valuation(result: Valuation) -> None:
    print(
        f"{result.instrument} | {result.as_of.isoformat()} | "
        f"intrinsic {result.intrinsic_toman:,.2f} toman/{result.unit} | "
        f"market {result.market_toman:,.2f} toman/{result.unit} | "
        f"premium {result.premium_toman:+,.2f} toman ({result.premium_percent:+.2f}%)"
    )


if __name__ == "__main__":
    main()
