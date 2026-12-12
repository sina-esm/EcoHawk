from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import unittest

from ecohawk.valuation import (
    CoinSpec,
    Currency,
    Instrument,
    Quote,
    QuoteKind,
    Unit,
    Valuation,
    ValuationBasis,
    ValuationPolicy,
    value_gold_18,
    value_imami_coin,
)


class ValuationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.as_of = datetime(2026, 12, 7, 12, tzinfo=UTC)
        self.policy = ValuationPolicy(timedelta(minutes=5), timedelta(minutes=2))
        self.ounce = self.quote(Instrument.XAU_SPOT, "3110.34768", Currency.USD, Unit.TROY_OUNCE)
        self.usd = self.quote(Instrument.USD_FREE_MARKET, "80000", Currency.TOMAN, Unit.USD)
        self.gold = self.quote(Instrument.GOLD_18_IRAN, "6300000", Currency.TOMAN, Unit.GRAM)
        self.coin = self.quote(Instrument.IMAMI_COIN_IRAN, "61600000", Currency.TOMAN, Unit.COIN)
        self.spec = CoinSpec(Decimal("8"), Decimal("0.875"), "fixture", is_mock=True)

    def quote(self, instrument: Instrument, price: str, currency: Currency, unit: Unit) -> Quote:
        return Quote(
            instrument=instrument,
            price=Decimal(price),
            currency=currency,
            unit=unit,
            kind=QuoteKind.INDICATIVE,
            provider="mock-test",
            observed_at=self.as_of,
            retrieved_at=self.as_of,
            is_mock=True,
        )

    def gold_value(self) -> Valuation:
        return value_gold_18(self.ounce, self.usd, self.gold, as_of=self.as_of, policy=self.policy)

    def coin_value(self) -> Valuation:
        return value_imami_coin(
            self.ounce, self.usd, self.coin, self.spec, as_of=self.as_of, policy=self.policy
        )

    def test_gold_value_and_premium_are_exact_with_a_low_caller_precision(self) -> None:
        with localcontext() as context:
            context.prec = 3
            result = self.gold_value()

        self.assertEqual(result.intrinsic_toman, Decimal("6000000"))
        self.assertEqual(result.market_toman, Decimal("6300000"))
        self.assertEqual(result.premium_toman, Decimal("300000"))
        self.assertEqual(result.premium_percent, Decimal("5"))
        self.assertEqual(result.quotes, (self.ounce, self.usd, self.gold))
        self.assertEqual(result.formula_version, "1")
        self.assertTrue(result.is_mock)

    def test_iranian_rial_inputs_are_converted_to_toman(self) -> None:
        self.usd = replace(self.usd, currency=Currency.IRR, price=Decimal("800000"))
        self.gold = replace(self.gold, currency=Currency.IRR, price=Decimal("57000000"))

        result = self.gold_value()

        self.assertEqual(result.intrinsic_toman, Decimal("6000000"))
        self.assertEqual(result.market_toman, Decimal("5700000"))
        self.assertEqual(result.premium_percent, Decimal("-5"))

    def test_coin_value_uses_weight_and_fineness(self) -> None:
        result = self.coin_value()

        self.assertEqual(result.intrinsic_toman, Decimal("56000000"))
        self.assertEqual(result.premium_toman, Decimal("5600000"))
        self.assertEqual(result.premium_percent, Decimal("10"))
        self.assertEqual(result.coin_spec, self.spec)

    def test_rejects_an_ounce_already_quoted_in_toman(self) -> None:
        self.ounce = replace(self.ounce, currency=Currency.TOMAN)

        with self.assertRaisesRegex(ValueError, "cannot be converted with a USD exchange rate"):
            self.gold_value()

    def test_local_currency_ounce_is_used_directly_with_no_exchange_rate(self) -> None:
        ounce = replace(self.ounce, currency=Currency.TOMAN, price=Decimal("248827814.4"))

        result = value_gold_18(ounce, None, self.gold, as_of=self.as_of, policy=self.policy)

        self.assertEqual(result.intrinsic_toman, Decimal("6000000"))
        self.assertEqual(result.premium_percent, Decimal("5"))
        self.assertEqual(result.basis, ValuationBasis.LOCAL_CURRENCY_OUNCE)
        self.assertEqual(result.quotes, (ounce, self.gold))

    def test_dollar_ounce_requires_an_exchange_rate(self) -> None:
        with self.assertRaisesRegex(ValueError, "requires the free-market exchange rate"):
            value_gold_18(self.ounce, None, self.gold, as_of=self.as_of, policy=self.policy)

    def test_rejects_wrong_unit_or_quote_kind(self) -> None:
        gold = self.gold
        for invalid in (replace(gold, unit=Unit.COIN), replace(gold, kind=QuoteKind.BID)):
            with self.subTest(quote=invalid):
                self.gold = invalid
                with self.assertRaisesRegex(ValueError, "gold_18_iran"):
                    self.gold_value()

    def test_refetching_an_old_quote_does_not_make_it_fresh(self) -> None:
        self.ounce = replace(self.ounce, observed_at=self.as_of - timedelta(minutes=6))

        with self.assertRaisesRegex(ValueError, "is stale"):
            self.gold_value()

    def test_rejects_individually_fresh_quotes_with_excessive_skew(self) -> None:
        self.usd = replace(self.usd, observed_at=self.as_of - timedelta(minutes=3))

        with self.assertRaisesRegex(ValueError, "too far apart"):
            self.gold_value()

    def test_replay_rejects_quotes_received_after_valuation_time(self) -> None:
        self.usd = replace(self.usd, retrieved_at=self.as_of + timedelta(seconds=1))

        with self.assertRaisesRegex(ValueError, "was not available"):
            self.gold_value()

    def test_rejects_mixed_mock_and_live_quotes(self) -> None:
        self.ounce = replace(self.ounce, is_mock=False)

        with self.assertRaisesRegex(ValueError, "mix mock and live"):
            self.gold_value()

    def test_rejects_mock_coin_specification_for_live_quotes(self) -> None:
        self.ounce = replace(self.ounce, is_mock=False)
        self.usd = replace(self.usd, is_mock=False)
        self.coin = replace(self.coin, is_mock=False)

        with self.assertRaisesRegex(ValueError, "specification and prices"):
            self.coin_value()

    def test_normalizes_timezone_aware_inputs_to_utc(self) -> None:
        local_time = self.as_of.astimezone(timezone(timedelta(hours=3, minutes=30)))
        self.ounce = replace(self.ounce, observed_at=local_time, retrieved_at=local_time)

        self.assertIs(self.gold_value().quotes[0].observed_at.tzinfo, UTC)

    def test_rejects_naive_timestamp(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            replace(self.usd, observed_at=self.as_of.replace(tzinfo=None))

    def test_rejects_invalid_prices(self) -> None:
        for invalid in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(price=invalid):
                with self.assertRaisesRegex(ValueError, "positive, finite Decimal"):
                    replace(self.usd, price=Decimal(invalid))

    def test_rejects_fineness_over_one(self) -> None:
        with self.assertRaisesRegex(ValueError, "fraction at most 1"):
            replace(self.spec, fineness=Decimal("1.001"))
