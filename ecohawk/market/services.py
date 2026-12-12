"""Persist quotes and build a shared radar snapshot for both clients."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from ecohawk.demo import DEMO_COIN_SPEC, DEMO_POLICY, DEMO_PROVIDER, demo_quotes
from ecohawk.valuation import (
    CoinSpec,
    Currency,
    Instrument,
    Quote,
    QuoteKind,
    Valuation,
    ValuationPolicy,
    ValuationUnavailable,
    value_gold_18,
    value_imami_coin,
)

from .arzhaam import PROVIDER_CODE, VALUATION_POLICY
from .currency_catalog import CRYPTO_MARKETS, CURRENCY_GROUPS
from .currency_feed import CURRENCY_POLL_INTERVAL
from .gold_api import PROVIDER_CODE as GOLD_PROVIDER_CODE
from .models import IngestionFeed, IngestionRun, MarketInstrument, Provider, QuoteObservation
from .reference import IMAMI_COIN_SPEC


MARKET_NAMES = {
    Instrument.XAU_SPOT: "اونس جهانی طلا",
    Instrument.GOLD_18_IRAN: "طلای ۱۸ عیار",
    Instrument.IMAMI_COIN_IRAN: "سکهٔ امامی",
    **{
        instrument: name
        for assets in CURRENCY_GROUPS.values()
        for instrument, _, name in assets.values()
    },
}
RADAR_INSTRUMENTS = (Instrument.GOLD_18_IRAN, Instrument.IMAMI_COIN_IRAN)
RADAR_INPUTS = (Instrument.XAU_SPOT, Instrument.USD_FREE_MARKET, *RADAR_INSTRUMENTS)
DEMO_CRYPTO_PRICES = {
    "usdt": "81000",
    "btc": "6500000000",
    "eth": "275000000",
    "bnb": "51000000",
    "xrp": "175000",
    "ltc": "8400000",
}


@transaction.atomic
def store_demo_snapshot(at: datetime, *, with_crypto: bool = False) -> int:
    if timezone.is_naive(at):
        raise ValueError("The snapshot time must include a timezone")
    retrieved_at = at.astimezone(UTC)
    observed_at = retrieved_at.replace(second=0, microsecond=0)
    source_key = observed_at.isoformat(timespec="minutes")
    provider, _ = Provider.objects.get_or_create(
        pk=DEMO_PROVIDER,
        defaults={"name": "دادهٔ آزمایشی EcoHawk", "is_mock": True},
    )
    quotes = list(demo_quotes(observed_at))
    if with_crypto:
        quotes.extend(
            Quote(
                instrument=instrument, unit=unit, price=Decimal(DEMO_CRYPTO_PRICES[asset]),
                currency=Currency.TOMAN, kind=QuoteKind.INDICATIVE, provider=DEMO_PROVIDER,
                observed_at=observed_at, retrieved_at=retrieved_at, is_mock=True,
            )
            for asset, (instrument, unit, _) in CRYPTO_MARKETS.items()
        )
    observations = ((source_key, replace(quote, retrieved_at=retrieved_at)) for quote in quotes)
    return store_quotes(provider, observations)


@transaction.atomic
def store_quotes(provider: Provider, observations: Iterable[tuple[str, Quote]]) -> int:
    created_count = 0
    for source_key, quote in observations:
        if quote.provider != provider.pk or quote.is_mock != provider.is_mock:
            raise ValueError("Quote provider and source classification must match")
        instrument, _ = MarketInstrument.objects.get_or_create(
            pk=quote.instrument, defaults={"name": MARKET_NAMES[quote.instrument]}
        )
        source_fields = {
            "price": quote.price,
            "currency": quote.currency,
            "unit": quote.unit,
            "kind": quote.kind,
            "observed_at": quote.observed_at,
        }
        observation, created = QuoteObservation.objects.get_or_create(
            instrument=instrument,
            provider=provider,
            source_key=source_key,
            defaults={**source_fields, "retrieved_at": quote.retrieved_at},
        )
        if not created and any(getattr(observation, key) != value for key, value in source_fields.items()):
            raise ValueError(f"Conflicting observation for {quote.instrument} at {source_key}")
        created_count += int(created)
    return created_count


@dataclass(frozen=True)
class RadarSnapshot:
    as_of: datetime
    quotes: dict[Instrument, Quote]
    is_mock: bool
    policy: ValuationPolicy
    coin_spec: CoinSpec
    provider_status: str | None

    def value(self, instrument: Instrument) -> Valuation:
        if instrument not in RADAR_INSTRUMENTS:
            raise ValueError(f"The radar does not value {instrument}")
        if self.provider_status and self.provider_status != "ok":
            raise ValuationUnavailable(self.provider_status, "The latest provider request failed")
        ounce = self.quotes.get(Instrument.XAU_SPOT)
        requires_fx = ounce is not None and ounce.currency == Currency.USD
        required = (Instrument.XAU_SPOT, instrument)
        if requires_fx:
            required += (Instrument.USD_FREE_MARKET,)
        missing = [code.value for code in required if code not in self.quotes]
        if missing:
            raise ValuationUnavailable("missing_quotes", f"Required quotes are missing: {', '.join(missing)}")
        ounce, local = self.quotes[Instrument.XAU_SPOT], self.quotes[instrument]
        usd = self.quotes[Instrument.USD_FREE_MARKET] if requires_fx else None
        if instrument == Instrument.GOLD_18_IRAN:
            return value_gold_18(ounce, usd, local, as_of=self.as_of, policy=self.policy)
        return value_imami_coin(ounce, usd, local, self.coin_spec, as_of=self.as_of, policy=self.policy)


def load_radar(*, as_of: datetime | None = None, is_mock: bool | None = None) -> RadarSnapshot:
    as_of = as_of if as_of is not None else timezone.now()
    if timezone.is_naive(as_of):
        raise ValueError("The radar time must include a timezone")
    as_of = as_of.astimezone(UTC)
    if is_mock is None:
        is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    provider_code = DEMO_PROVIDER if is_mock else PROVIDER_CODE
    provider_status = None
    fallback_ounce = None
    if not is_mock:
        run = (
            IngestionRun.objects.filter(provider_id=provider_code, feed=IngestionFeed.RADAR, completed_at__lte=as_of)
            .exclude(status="superseded")
            .select_related("fallback_ounce__provider")
            .order_by("-started_at", "-pk")
            .first()
        )
        if run is not None:
            provider_status = run.status
            fallback_ounce = run.fallback_ounce
    quotes = _latest_quotes(RADAR_INPUTS, is_mock=is_mock, as_of=as_of)
    if fallback_ounce is not None:
        quotes[Instrument.XAU_SPOT] = fallback_ounce.as_quote()
    return RadarSnapshot(
        as_of=as_of,
        quotes=quotes,
        is_mock=is_mock,
        policy=DEMO_POLICY if is_mock else VALUATION_POLICY,
        coin_spec=DEMO_COIN_SPEC if is_mock else IMAMI_COIN_SPEC,
        provider_status=provider_status,
    )


def load_crypto_quotes(*, as_of: datetime) -> tuple[bool, dict[Instrument, Quote]]:
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    instruments = tuple(instrument for instrument, _, _ in CRYPTO_MARKETS.values())
    return is_mock, _latest_quotes(instruments, is_mock=is_mock, as_of=as_of)


def load_market_quotes(*, as_of: datetime) -> tuple[bool, dict[Instrument, Quote]]:
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    quotes = _latest_quotes(tuple(MARKET_NAMES), is_mock=is_mock, as_of=as_of, include_fallback_ounce=True)
    return is_mock, quotes


def quote_is_stale(quote: Quote, *, as_of: datetime) -> bool:
    if quote.is_mock:
        max_age = DEMO_POLICY.max_age
    elif quote.instrument in (Instrument.XAU_SPOT, *RADAR_INSTRUMENTS):
        max_age = VALUATION_POLICY.max_age
    else:
        max_age = CURRENCY_POLL_INTERVAL
    return as_of - quote.observed_at > max_age


@dataclass(frozen=True)
class QuoteHistory:
    is_mock: bool
    latest: Quote | None
    baseline: Quote | None = None
    change_percent: Decimal | None = None
    is_stale: bool = False


def load_quote_history(instrument: Instrument, *, as_of: datetime | None = None) -> QuoteHistory:
    as_of = as_of if as_of is not None else timezone.now()
    if timezone.is_naive(as_of):
        raise ValueError("The history time must include a timezone")
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    latest = _latest_quotes(
        (instrument,), is_mock=is_mock, as_of=as_of, include_fallback_ounce=instrument == Instrument.XAU_SPOT,
    ).get(instrument)
    if latest is None:
        return QuoteHistory(is_mock, None)

    is_stale = quote_is_stale(latest, as_of=as_of)
    target = latest.observed_at - timedelta(days=1)
    baseline_row = (
        QuoteObservation.objects.filter(
            instrument_id=instrument, provider_id=latest.provider, provider__is_mock=is_mock,
            currency=latest.currency, unit=latest.unit, kind=latest.kind, retrieved_at__lte=as_of,
            observed_at__range=(target - CURRENCY_POLL_INTERVAL, target),
        )
        .select_related("provider")
        .order_by("-observed_at", "-retrieved_at", "-pk")
        .first()
    )
    if baseline_row is None:
        return QuoteHistory(is_mock, latest, is_stale=is_stale)

    baseline = baseline_row.as_quote()
    with localcontext(prec=50):
        change = (latest.price - baseline.price) / baseline.price * 100
    return QuoteHistory(is_mock, latest, baseline, change, is_stale)


CHART_WINDOW = timedelta(hours=24)


def load_quote_series(
    instrument: Instrument, *, as_of: datetime, window: timedelta = CHART_WINDOW, is_mock: bool | None = None,
) -> tuple[Quote, ...]:
    if timezone.is_naive(as_of):
        raise ValueError("The series time must include a timezone")
    if is_mock is None:
        is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    latest = _latest_quotes(
        (instrument,), is_mock=is_mock, as_of=as_of, include_fallback_ounce=instrument == Instrument.XAU_SPOT,
    ).get(instrument)
    start = as_of - window
    if latest is None or latest.observed_at < start:
        return ()
    observations = (
        QuoteObservation.objects.filter(
            instrument_id=instrument, provider_id=latest.provider, provider__is_mock=is_mock,
            currency=latest.currency, unit=latest.unit, kind=latest.kind, retrieved_at__lte=as_of,
            observed_at__range=(start, as_of),
        )
        .select_related("provider")
        .annotate(revision=Window(
            expression=RowNumber(), partition_by=F("observed_at"),
            order_by=(F("retrieved_at").desc(), F("pk").desc()),
        ))
        .filter(revision=1)
        .order_by("observed_at")
    )
    return tuple(observation.as_quote() for observation in observations)


def _latest_quotes(
    instruments: tuple[Instrument, ...], *, is_mock: bool, as_of: datetime, include_fallback_ounce: bool = False,
) -> dict[Instrument, Quote]:
    sources = Q(provider_id=DEMO_PROVIDER if is_mock else PROVIDER_CODE)
    if include_fallback_ounce and not is_mock:
        sources |= Q(provider_id=GOLD_PROVIDER_CODE, instrument_id=Instrument.XAU_SPOT)
    observations = (
        QuoteObservation.objects.filter(
            sources, provider__is_mock=is_mock, instrument_id__in=instruments, retrieved_at__lte=as_of,
        )
        .select_related("provider")
        .annotate(
            series_position=Window(
                expression=RowNumber(),
                partition_by=F("instrument_id"),
                order_by=(F("observed_at").desc(), F("retrieved_at").desc(), F("pk").desc()),
            )
        )
        .filter(series_position=1)
    )
    return {Instrument(observation.instrument_id): observation.as_quote() for observation in observations}
