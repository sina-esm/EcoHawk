from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings

from ecohawk.valuation import Instrument

from .ingestion import poll_arzhaam
from .models import IngestionFeed, IngestionRun, QuoteObservation
from .services import load_radar


NOW = datetime(2026, 12, 7, 12, 0, 20, tzinfo=UTC)
FIAT_AND_TETHER = {
    "usd": 80000, "eur": 90000, "aed": 22000, "gbp": 103000, "try": 1900,
    "cny": 11000, "cad": 58000, "iqd": 61, "usdt": 80500,
}
CRYPTO = {"btc": 8_100_000_000, "eth": 250_000_000, "bnb": 46_000_000, "xrp": 45_000, "ltc": 6_700_000}
RADAR = {"usd": 80000, "gold_xau": 3110.34768, "gold_18": 6300000, "coin_emami": 62000}
META = {"currency": None, "source": "live", "cacheAgeMs": 125000}


def batch_response(prices, *, at):
    return httpx.Response(200, json={
        "meta": META,
        "rates": [{"assetId": asset, "price": price, "updatedAt": at.isoformat()} for asset, price in prices.items()],
    })


@override_settings(ECOHAWK_RADAR_SOURCE="arzhaam")
class CurrencyFeedTests(TestCase):
    def poll(self, at=NOW, *, feed=IngestionFeed.CURRENCIES, failed_asset=None, rate_limited=False):
        requests = []

        def responder(request):
            self.assertEqual(request.headers["X-App-Key"], "fixture-key")
            self.assertEqual(request.url.host, "arzhaam.ir")
            if request.url.path == "/api/rates/latest":
                prices = RADAR if feed == IngestionFeed.RADAR else FIAT_AND_TETHER
                self.assertEqual(set(request.url.params["assets"].split(",")), set(prices))
                requests.append("latest")
                return batch_response(prices, at=at)

            self.assertEqual(request.url.path, "/api/rates/convert")
            self.assertEqual((request.url.params["to"], request.url.params["amount"]), ("toman", "1"))
            asset = request.url.params["from"]
            requests.append(asset)
            if asset == failed_asset and rate_limited:
                return httpx.Response(429, headers={"Retry-After": "600"})
            return httpx.Response(200, json={
                "meta": META,
                "from": {
                    "assetId": asset,
                    "unit": "USD" if asset == failed_asset else asset.upper(),
                    "priceToman": CRYPTO[asset],
                    "price": 1,
                    "updatedAt": at.isoformat(),
                },
            })

        with (
            httpx.Client(transport=httpx.MockTransport(responder)) as client,
            patch("ecohawk.market.ingestion.timezone.now", return_value=at),
            patch("ecohawk.market.arzhaam.datetime", wraps=datetime) as provider_clock,
        ):
            provider_clock.now.return_value = at
            result = poll_arzhaam(client, "fixture-key", feed=feed)
        return result, requests

    def test_ingests_fiat_tether_bitcoin_and_altcoins_using_explicit_toman_conversion(self):
        result, calls = self.poll()

        self.assertEqual((result.status, result.new_quotes), ("ok", 14))
        self.assertEqual(calls, ["latest", *CRYPTO])
        bitcoin = QuoteObservation.objects.get(instrument_id=Instrument.BTC_IRAN)
        self.assertEqual((bitcoin.price, bitcoin.currency, bitcoin.unit), (Decimal("8100000000"), "toman", "BTC"))
        tether = QuoteObservation.objects.get(instrument_id=Instrument.USDT_IRAN)
        self.assertEqual((tether.price, tether.currency, tether.unit), (Decimal("80500"), "toman", "USDT"))
        self.assertEqual(tether.observed_at, NOW)
        self.assertEqual(IngestionRun.objects.get().feed, IngestionFeed.CURRENCIES)

    def test_currency_cadence_is_hourly_and_does_not_delay_radar(self):
        first, _ = self.poll()
        later = NOW + timedelta(minutes=3)
        early_currency, currency_calls = self.poll(later)
        radar, radar_calls = self.poll(later, feed=IngestionFeed.RADAR)

        self.assertEqual(first.next_attempt_at, NOW + timedelta(hours=1))
        self.assertEqual((early_currency.status, early_currency.next_attempt_at), ("deferred", first.next_attempt_at))
        self.assertEqual(currency_calls, [])
        self.assertEqual((radar.status, radar_calls), ("ok", ["latest"]))
        self.assertEqual(radar.next_attempt_at, later + timedelta(minutes=3))

    def test_bad_crypto_is_omitted_and_partial_currency_feed_does_not_block_radar(self):
        self.poll(feed=IngestionFeed.RADAR)
        at = NOW + timedelta(minutes=1)
        result, _ = self.poll(at, failed_asset="btc")

        self.assertEqual((result.status, result.new_quotes), ("provider_missing_quotes", 13))
        self.assertEqual(result.detail, "Missing usable rates for btc")
        self.assertFalse(QuoteObservation.objects.filter(instrument_id=Instrument.BTC_IRAN).exists())
        self.assertTrue(QuoteObservation.objects.filter(instrument_id=Instrument.ETH_IRAN).exists())
        snapshot = load_radar(as_of=at)
        self.assertEqual(snapshot.provider_status, "ok")
        self.assertEqual(snapshot.value(Instrument.GOLD_18_IRAN).intrinsic_toman, Decimal("6000000"))
        self.assertNotIn(Instrument.ETH_IRAN, snapshot.quotes)

    def test_arzhaam_retry_after_stops_remaining_requests_and_applies_to_both_feeds(self):
        result, calls = self.poll(failed_asset="btc", rate_limited=True)
        radar, radar_calls = self.poll(NOW + timedelta(minutes=3), feed=IngestionFeed.RADAR)

        self.assertEqual((result.status, result.new_quotes, calls), ("provider_rate_limited", 9, ["latest", "btc"]))
        self.assertEqual((radar.status, radar.next_attempt_at), ("deferred", NOW + timedelta(minutes=10)))
        self.assertEqual(radar_calls, [])
        resumed, resumed_calls = self.poll(NOW + timedelta(minutes=10), feed=IngestionFeed.RADAR)
        self.assertEqual((resumed.status, resumed_calls), ("ok", ["latest"]))
