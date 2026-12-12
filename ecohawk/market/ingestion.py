"""Coordinate ingestion attempts and persist valid batches atomically."""

from dataclasses import dataclass
from datetime import datetime

import httpx
from django.db import transaction
from django.utils import timezone

from ecohawk.valuation import Currency, Instrument, Quote

from .arzhaam import POLL_INTERVAL, PROVIDER_CODE, VALUATION_POLICY, ArzhaamError, fetch_quotes
from .currency_feed import CURRENCY_POLL_INTERVAL, fetch_currency_quotes
from .gold_api import GoldApiError, fetch_gold_spot
from .models import IngestionFeed, IngestionRun, Provider, QuoteObservation
from .services import RADAR_INSTRUMENTS, store_quotes


LOCAL_INSTRUMENTS = {Instrument.USD_FREE_MARKET, *RADAR_INSTRUMENTS}


@dataclass(frozen=True)
class PollResult:
    status: str
    next_attempt_at: datetime
    new_quotes: int = 0
    detail: str | None = None
    fallback_provider: str | None = None


def poll_arzhaam(client: httpx.Client, api_key: str, *, feed: str = IngestionFeed.RADAR) -> PollResult:
    if feed not in IngestionFeed.values:
        raise ValueError(f"Unsupported Arzhaam feed {feed}")
    run = _claim_attempt(feed)
    if isinstance(run, PollResult):
        return run
    if feed == IngestionFeed.CURRENCIES:
        quotes, error = fetch_currency_quotes(client, api_key)
        return _complete_attempt(run, error=error, quotes=quotes, fallback_ounce=None)
    quotes, error = _fetch_primary(client, api_key)
    fallback_ounce = None
    if _needs_fallback(quotes, error, now=timezone.now()):
        try:
            fallback_ounce = fetch_gold_spot(client, max_age=VALUATION_POLICY.max_age)
        except GoldApiError as exc:
            error = exc
        else:
            error = None
    return _complete_attempt(run, error=error, quotes=quotes, fallback_ounce=fallback_ounce)


def _fetch_primary(client: httpx.Client, api_key: str) -> tuple[tuple[Quote, ...], ArzhaamError | None]:
    try:
        return fetch_quotes(client, api_key), None
    except ArzhaamError as exc:
        return exc.partial_quotes, exc


def _needs_fallback(quotes: tuple[Quote, ...], error: ArzhaamError | None, *, now: datetime) -> bool:
    if error is not None and error.code != "provider_missing_quotes":
        return False
    by_instrument = {quote.instrument: quote for quote in quotes}
    if not LOCAL_INSTRUMENTS.issubset(by_instrument):
        return False
    fresh_since = now - VALUATION_POLICY.max_age
    fx = by_instrument[Instrument.USD_FREE_MARKET]
    if fx.observed_at < fresh_since or all(by_instrument[asset].observed_at < fresh_since for asset in RADAR_INSTRUMENTS):
        return False
    ounce = by_instrument.get(Instrument.XAU_SPOT)
    return ounce is None or ounce.observed_at < fresh_since


@transaction.atomic
def _claim_attempt(feed: str) -> IngestionRun | PollResult:
    provider, _ = Provider.objects.get_or_create(
        pk=PROVIDER_CODE, defaults={"name": "ارزهام", "is_mock": False}
    )
    provider = Provider.objects.select_for_update().get(pk=provider.pk)
    if provider.is_mock:
        raise ValueError("The Arzhaam provider code is already assigned to a mock provider")
    now = timezone.now()
    latest = _latest_attempt(provider, feed)
    provider_retry_at = (
        IngestionRun.objects.filter(provider=provider, provider_retry_at__gt=now)
        .order_by("-provider_retry_at")
        .values_list("provider_retry_at", flat=True)
        .first()
    )
    allowed_at = max(now, latest.next_attempt_at if latest is not None else now, provider_retry_at or now)
    if allowed_at > now:
        return PollResult("deferred", allowed_at)
    interval = CURRENCY_POLL_INTERVAL if feed == IngestionFeed.CURRENCIES else POLL_INTERVAL
    return IngestionRun.objects.create(provider=provider, feed=feed, started_at=now, next_attempt_at=now + interval)


def _latest_attempt(provider: Provider, feed: str) -> IngestionRun | None:
    return IngestionRun.objects.filter(provider=provider, feed=feed).order_by("-started_at", "-pk").first()


def _source_key(quote: Quote) -> str:
    key = f"{quote.observed_at.isoformat()}:{quote.price:f}"
    return key if quote.currency == Currency.TOMAN else f"{key}:{quote.currency.value}"


@transaction.atomic
def _complete_attempt(
    run: IngestionRun,
    *,
    error: ArzhaamError | GoldApiError | None,
    quotes: tuple[Quote, ...],
    fallback_ounce: Quote | None,
) -> PollResult:
    provider = Provider.objects.select_for_update().get(pk=run.provider_id)
    latest = _latest_attempt(provider, run.feed)
    if latest is None or latest.pk != run.pk:
        run.status = "superseded"
    else:
        if quotes:
            run.new_quotes = store_quotes(provider, ((_source_key(quote), quote) for quote in quotes))
        if fallback_ounce is not None:
            gold_provider, _ = Provider.objects.get_or_create(
                pk=fallback_ounce.provider, defaults={"name": "Gold API", "is_mock": False}
            )
            key = _source_key(fallback_ounce)
            run.new_quotes += store_quotes(gold_provider, ((key, fallback_ounce),))
            run.fallback_ounce = QuoteObservation.objects.get(
                provider=gold_provider, instrument_id=Instrument.XAU_SPOT, source_key=key
            )
        run.status = error.code if error is not None else "ok"

    run.completed_at = timezone.now()
    if error is not None and error.retry_after:
        retry_at = run.completed_at + error.retry_after
        run.next_attempt_at = max(run.next_attempt_at, retry_at)
        if isinstance(error, ArzhaamError):
            run.provider_retry_at = retry_at
    run.save(update_fields=("status", "completed_at", "next_attempt_at", "provider_retry_at", "new_quotes", "fallback_ounce"))
    next_attempt_at = latest.next_attempt_at if run.status == "superseded" and latest else run.next_attempt_at
    return PollResult(
        status=run.status,
        next_attempt_at=next_attempt_at,
        new_quotes=run.new_quotes,
        detail=error.detail if error is not None else None,
        fallback_provider=run.fallback_ounce.provider_id if run.fallback_ounce is not None else None,
    )
