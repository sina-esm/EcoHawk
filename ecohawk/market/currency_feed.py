"""Collect fiat and crypto quotes for the hourly Arzhaam feed."""

from datetime import timedelta

import httpx

from ecohawk.valuation import Quote

from .arzhaam import ArzhaamError, fetch_quotes, fetch_toman_quote
from .currency_catalog import CURRENCY_GROUPS


CURRENCY_POLL_INTERVAL = timedelta(hours=1)
LOCAL_ASSETS = {
    asset: (instrument, unit)
    for group in ("fiat", "tether")
    for asset, (instrument, unit, _) in CURRENCY_GROUPS[group].items()
}
CRYPTO_ASSETS = {
    asset: (instrument, unit)
    for group in ("bitcoin", "altcoins")
    for asset, (instrument, unit, _) in CURRENCY_GROUPS[group].items()
}


def fetch_currency_quotes(client: httpx.Client, api_key: str) -> tuple[tuple[Quote, ...], ArzhaamError | None]:
    try:
        quotes = list(fetch_quotes(client, api_key, assets=LOCAL_ASSETS))
    except ArzhaamError as exc:
        if exc.code != "provider_missing_quotes":
            return exc.partial_quotes, exc
        quotes = list(exc.partial_quotes)

    for asset, (instrument, unit) in CRYPTO_ASSETS.items():
        try:
            quotes.append(fetch_toman_quote(client, api_key, asset, instrument, unit))
        except ArzhaamError as exc:
            if exc.retry_after or exc.code in {"provider_rate_limited", "provider_access_denied"}:
                return tuple(quotes), exc

    received = {quote.instrument for quote in quotes}
    missing = [asset for asset, (instrument, _) in (LOCAL_ASSETS | CRYPTO_ASSETS).items() if instrument not in received]
    if missing:
        return tuple(quotes), ArzhaamError("provider_missing_quotes", detail=f"Missing usable rates for {', '.join(missing)}")
    return tuple(quotes), None
