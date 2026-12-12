from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings

from ecohawk.demo import DEMO_PROVIDER
from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit

from .models import Provider
from .services import load_quote_history, load_quote_series, store_quotes
from .telegram import price_chart, price_history


NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
DAY = timedelta(days=1)


@override_settings(ECOHAWK_RADAR_SOURCE="arzhaam")
class QuoteHistoryTests(TestCase):
    def store(self, price, at, *, received=None, is_mock=False, currency=Currency.TOMAN):
        provider, _ = Provider.objects.get_or_create(
            code=DEMO_PROVIDER if is_mock else "arzhaam", defaults={"name": "Fixture", "is_mock": is_mock}
        )
        quote = Quote(
            instrument=Instrument.BTC_IRAN, price=Decimal(price), currency=currency, unit=Unit.BTC,
            kind=QuoteKind.INDICATIVE, provider=provider.pk, observed_at=at, retrieved_at=received or at,
            is_mock=is_mock,
        )
        store_quotes(provider, ((f"{at.isoformat()}:{currency}:{price}", quote),))

    def test_selects_comparable_baseline_at_or_before_target(self):
        self.store("110", NOW)
        self.store("101", NOW - DAY + timedelta(seconds=1))
        self.store("100", NOW - DAY - timedelta(minutes=10))
        self.store("90", NOW - DAY, currency=Currency.USD)
        self.store("80", NOW - DAY, is_mock=True)
        self.store("75", NOW - DAY, received=NOW + timedelta(seconds=1))
        history = load_quote_history(Instrument.BTC_IRAN, as_of=NOW)
        self.assertEqual(history.baseline.price, Decimal("100"))
        self.assertEqual(history.change_percent, Decimal("10"))
        self.assertFalse(history.is_stale)

    def test_old_baseline_outside_tolerance_leaves_change_unavailable(self):
        latest_time = NOW - timedelta(hours=2)
        self.store("110", latest_time)
        self.store("100", latest_time - DAY - timedelta(hours=2))
        history = load_quote_history(Instrument.BTC_IRAN, as_of=NOW)
        self.assertEqual(history.latest.observed_at, latest_time)
        self.assertTrue(history.is_stale)
        self.assertIsNone(history.change_percent)

    def test_history_does_not_read_quotes_from_the_other_mode(self):
        self.store("110", NOW, is_mock=True)
        self.assertIsNone(load_quote_history(Instrument.BTC_IRAN, as_of=NOW).latest)
        with override_settings(ECOHAWK_RADAR_SOURCE="mock"):
            self.assertTrue(load_quote_history(Instrument.BTC_IRAN, as_of=NOW).latest.is_mock)

    def test_telegram_displays_change_and_reference_time(self):
        self.store("110", NOW)
        self.store("100", NOW - DAY)
        message = AsyncMock()
        with patch("ecohawk.market.services.timezone.now", return_value=NOW):
            async_to_sync(price_history)(message, Mock(args="BTC"))
        text = message.answer.await_args.args[0]
        self.assertIn("110 تومان", text)
        self.assertIn("+10.00٪", text)
        self.assertIn("2026-12-07 15:30", text)

    def test_chart_includes_only_24h_observations_and_the_latest_revision(self):
        at = NOW - timedelta(hours=4)
        self.store("100", NOW - DAY - timedelta(seconds=1))
        self.store("102", at, received=at + timedelta(minutes=1))
        self.store("103", at, received=at + timedelta(minutes=2))
        self.store("104", at, received=NOW + timedelta(seconds=1))
        self.store("105", NOW - timedelta(hours=1), is_mock=True)
        self.store("110", NOW)
        points = load_quote_series(Instrument.BTC_IRAN, as_of=NOW)
        self.assertEqual([(point.observed_at, point.price) for point in points], [(at, Decimal("103")), (NOW, Decimal("110"))])

    def test_telegram_sends_a_png_for_one_point_and_text_when_empty(self):
        message = AsyncMock()
        with patch("ecohawk.market.telegram.timezone.now", return_value=NOW):
            async_to_sync(price_chart)(message, Mock(args="BTC"))
            self.assertIn("نمودار ۲۴ ساعته —", message.answer.await_args.args[0])
            message.answer_photo.assert_not_awaited()
            self.store("110", NOW, is_mock=True)
            with override_settings(ECOHAWK_RADAR_SOURCE="mock"):
                async_to_sync(price_chart)(message, Mock(args=None))
        image = message.answer_photo.await_args.args[0]
        self.assertEqual(image.filename, "btc-24h.png")
        self.assertTrue(image.data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn("دادهٔ آزمایشی", message.answer_photo.await_args.kwargs["caption"])
