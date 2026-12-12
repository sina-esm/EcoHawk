from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.test import TestCase, override_settings

from ecohawk.valuation import Instrument

from .alerts import claim_notification, configure_alert, evaluate_alerts, finish_notification, parse_threshold
from .models import CoinAlertEvent, IngestionRun, Provider, QuoteObservation
from .services import store_demo_snapshot
from .telegram import coin_alert


NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


@override_settings(ECOHAWK_RADAR_SOURCE="mock")
class CoinAlertTests(TestCase):
    def setUp(self):
        store_demo_snapshot(NOW)
        self.enterContext(patch("ecohawk.market.alerts.timezone.now", return_value=NOW))

    def set_coin_price(self, price):
        QuoteObservation.objects.filter(instrument_id=Instrument.IMAMI_COIN_IRAN).update(price=Decimal(price))

    def test_baseline_crossing_equality_and_rearm(self):
        configure_alert(123, Decimal("12.5"))
        self.assertEqual(evaluate_alerts(), 0)
        self.set_coin_price("63000000")
        self.assertEqual(evaluate_alerts(), 1)
        self.assertEqual(evaluate_alerts(), 0)
        self.set_coin_price("61600000")
        self.assertEqual(evaluate_alerts(), 0)
        self.set_coin_price("64000000")
        self.assertEqual(evaluate_alerts(), 1)
        self.assertEqual(CoinAlertEvent.objects.count(), 2)

    def test_first_value_above_threshold_is_only_a_baseline(self):
        configure_alert(123, Decimal("8"))
        self.assertEqual(evaluate_alerts(), 0)
        self.assertFalse(CoinAlertEvent.objects.exists())

    def test_stale_data_is_skipped_and_delivery_is_claimed_only_once(self):
        configure_alert(123, Decimal("12.5"))
        evaluate_alerts()
        self.set_coin_price("63000000")
        with patch("ecohawk.market.alerts.timezone.now", return_value=NOW + timedelta(minutes=6)):
            self.assertEqual(evaluate_alerts(), 0)
        self.assertEqual(evaluate_alerts(), 1)
        with override_settings(ECOHAWK_RADAR_SOURCE="arzhaam"):
            self.assertIsNone(claim_notification())
        event = claim_notification()
        self.assertIsNone(claim_notification())
        finish_notification(event.pk, CoinAlertEvent.Status.SENT)
        event.refresh_from_db()
        self.assertEqual(event.status, CoinAlertEvent.Status.SENT)

    def test_telegram_can_configure_and_disable_private_alert(self):
        message = AsyncMock()
        message.chat.id = 123
        async_to_sync(coin_alert)(message, Mock(args="۱۲٫۵"))
        self.assertIn("12.50", message.answer.await_args.args[0])
        evaluate_alerts()
        self.set_coin_price("63000000")
        self.assertEqual(evaluate_alerts(), 1)
        async_to_sync(coin_alert)(message, Mock(args="off"))
        self.assertIsNone(claim_notification())
        self.assertEqual(CoinAlertEvent.objects.get().status, CoinAlertEvent.Status.CANCELLED)

    def test_replay_lists_crossings_without_creating_notifications(self):
        provider = Provider.objects.create(code="arzhaam", name="Arzhaam", is_mock=False)
        for offset in range(3):
            at = NOW - timedelta(minutes=3 - offset)
            IngestionRun.objects.create(provider=provider, started_at=at, completed_at=at, next_attempt_at=at, status="ok")
        valuations = [Mock(value=Mock(return_value=Mock(premium_percent=Decimal(value)))) for value in ("5", "8", "9")]
        stdout = StringIO()
        with patch("ecohawk.market.management.commands.replay_coin_alerts.load_radar", side_effect=valuations):
            call_command("replay_coin_alerts", "8", since=(NOW - timedelta(hours=1)).isoformat(), stdout=stdout)
        self.assertIn("Detected 1 crossings", stdout.getvalue())
        self.assertFalse(CoinAlertEvent.objects.exists())

    def test_threshold_rejects_nonfinite_and_excess_precision(self):
        for value in ("NaN", "Infinity", "8.005"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_threshold(value)
