from datetime import UTC, datetime, timedelta
from dataclasses import replace
from decimal import Decimal
from io import StringIO
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings

from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit

from .models import CoinAlertEvent, IngestionRun, Provider, ScanNotification
from .scan_alerts import (
    active_hunts, claim_scan_notification, configure_hunt, configure_scan_alert,
    evaluate_scan_alerts, finish_scan_notification,
)
from .scanner import scan_series
from .services import store_quotes
from .telegram import scan_prices


NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


def quote(hours, price):
    at = NOW - timedelta(hours=hours)
    return Quote(Instrument.BTC_IRAN, Decimal(price), Currency.TOMAN, Unit.BTC,
                 QuoteKind.INDICATIVE, "arzhaam", at, at, False)


class ScannerTests(SimpleTestCase):
    def test_detects_move_without_including_it_in_the_baseline(self):
        previous = tuple(quote(hours, "100") for hours in range(13, 0, -1))
        result = scan_series((*previous, quote(0, "95")), as_of=NOW)
        self.assertEqual((result.status, result.change, result.typical), ("unusual", Decimal("-5"), Decimal("0")))
        self.assertEqual(result.baseline_count, 12)
        self.assertEqual(scan_series((*previous, quote(0, "100.5")), as_of=NOW).status, "typical")

    def test_gaps_do_not_become_hourly_returns(self):
        sparse = tuple(quote(hours, "100") for hours in range(25, 0, -2))
        result = scan_series((*sparse, quote(0, "105")), as_of=NOW)
        self.assertEqual((result.status, result.baseline_count), ("insufficient", 0))
        self.assertEqual(scan_series((quote(2, "100"), quote(0, "105")), as_of=NOW).status, "recent_gap")
        self.assertEqual(scan_series((quote(2, "100"),), as_of=NOW).status, "stale")

    def test_telegram_reports_window_and_reason(self):
        previous = tuple(quote(hours, "100") for hours in range(13, 0, -1))
        result = scan_series((*previous, quote(0, "104")), as_of=NOW)
        message = AsyncMock()
        with patch("ecohawk.market.telegram.scan_market", return_value={Instrument.BTC_IRAN: result}):
            async_to_sync(scan_prices)(message)
        text = message.answer.await_args.args[0]
        self.assertIn("+4.00٪", text)
        self.assertIn("تغییر غیرعادی", text)
        self.assertIn("حد فاصله از میانه", text)


@override_settings(ECOHAWK_RADAR_SOURCE="mock")
class ScannerReplayTests(TestCase):
    def test_replays_live_quotes_as_received_and_deduplicates_anomalies(self):
        provider = Provider.objects.create(code="arzhaam", name="Arzhaam", is_mock=False)
        quotes = [quote(hours, "100") for hours in range(13, 0, -1)]
        quotes.append(quote(0, "105"))
        revised_at = NOW + timedelta(minutes=3)
        quotes.append(replace(quote(0, "100"), retrieved_at=revised_at))
        store_quotes(provider, ((str(index), value) for index, value in enumerate(quotes)))
        for at in (NOW, NOW + timedelta(minutes=1), revised_at):
            IngestionRun.objects.create(
                provider=provider, started_at=at, completed_at=at, next_attempt_at=at, status="ok", new_quotes=1,
            )

        stdout = StringIO()
        call_command("replay_scanner", since=NOW.isoformat(), until=revised_at.isoformat(), stdout=stdout)

        report = stdout.getvalue()
        self.assertEqual(report.count("| detected "), 1)
        self.assertIn("change +5.00%", report)
        self.assertIn("Checked 3 ingestion checkpoints", report)
        self.assertIn("btc_iran | valid windows 1 | unusual windows 1 | checks typical=1, unusual=2", report)
        self.assertIn("usdt_iran | valid windows 0 | unusual windows 0 | checks missing=3", report)

    def test_requires_an_explicit_offset_in_date_bounds(self):
        with self.assertRaisesRegex(CommandError, "ISO 8601 timestamp with timezone"):
            call_command("replay_scanner", since="2026-12-08T12:00:00")


@override_settings(ECOHAWK_RADAR_SOURCE="arzhaam")
class ScanAlertTests(TestCase):
    def test_hunt_monitors_multiple_assets_without_duplicate_or_cross_mode_alerts(self):
        previous = tuple(quote(hours, "100") for hours in range(13, 0, -1))
        result = scan_series((*previous, quote(0, "105")), as_of=NOW)
        eur = Instrument.EUR_FREE_MARKET
        eth = Instrument.ETH_IRAN
        with patch("ecohawk.market.scan_alerts.timezone.now", return_value=NOW - timedelta(minutes=1)):
            configure_hunt(123, eth)
            configure_hunt(123, eur)
            configure_hunt(456, Instrument.BTC_IRAN)
            configure_scan_alert(456, True)
            with override_settings(ECOHAWK_RADAR_SOURCE="mock"):
                self.assertEqual(active_hunts(123), ())
                configure_hunt(789, eur)

        results = {Instrument.BTC_IRAN: result, eth: result, eur: result}
        with (
            patch("ecohawk.market.scan_alerts.timezone.now", return_value=NOW + timedelta(minutes=1)),
            patch("ecohawk.market.scan_alerts.scan_market", return_value=results) as scan,
        ):
            evaluate_scan_alerts()
            evaluate_scan_alerts()
            self.assertIn(eth, scan.call_args.kwargs["instruments"])
            self.assertCountEqual(
                ScanNotification.objects.values_list("subscription__chat_id", "instrument"),
                [(123, eth), (123, eur), (456, Instrument.BTC_IRAN)],
            )
            configure_hunt(123, eth, enabled=False)
            self.assertEqual(active_hunts(123), (eur,))
            self.assertEqual(ScanNotification.objects.get(instrument=eth).status, CoinAlertEvent.Status.CANCELLED)
            events = [claim_scan_notification(), claim_scan_notification()]
            self.assertCountEqual(
                [(event.subscription.chat_id, event.instrument) for event in events],
                [(123, eur), (456, Instrument.BTC_IRAN)],
            )
            for event in events:
                self.assertTrue(event.is_hunt)
                finish_scan_notification(event.pk, CoinAlertEvent.Status.SENT)
            evaluate_scan_alerts()
            self.assertIsNone(claim_scan_notification())

    def test_only_opted_in_mode_receives_one_notification_per_new_window(self):
        previous = tuple(quote(hours, "100") for hours in range(13, 0, -1))
        result = scan_series((*previous, quote(0, "105")), as_of=NOW)
        with patch("ecohawk.market.scan_alerts.timezone.now", return_value=NOW - timedelta(minutes=1)):
            configure_scan_alert(123, True)
            with override_settings(ECOHAWK_RADAR_SOURCE="mock"):
                configure_scan_alert(456, True)
        with patch("ecohawk.market.scan_alerts.timezone.now", return_value=NOW + timedelta(minutes=1)):
            configure_scan_alert(789, True)
            with patch("ecohawk.market.scan_alerts.scan_market", return_value={Instrument.BTC_IRAN: result}):
                evaluate_scan_alerts()
                evaluate_scan_alerts()
            event = claim_scan_notification()
            self.assertEqual(event.subscription.chat_id, 123)
            self.assertEqual(ScanNotification.objects.count(), 1)
            self.assertIsNone(claim_scan_notification())
            finish_scan_notification(event.pk, CoinAlertEvent.Status.PENDING, retry_after=60)
            self.assertIsNone(claim_scan_notification())
            configure_scan_alert(123, False)
            event.refresh_from_db()
            self.assertEqual(event.status, CoinAlertEvent.Status.CANCELLED)
