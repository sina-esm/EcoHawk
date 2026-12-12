"""Read the public Gold API spot quote in USD per troy ounce."""

from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation, localcontext

import httpx

from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit

from .network import retry_delay


PROVIDER_CODE = "gold-api"
QUOTE_URL = "https://api.gold-api.com/price/XAU"


class GoldApiError(Exception):
    def __init__(self, code: str, detail: str, *, retry_after: timedelta = timedelta()) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.retry_after = retry_after


def fetch_gold_spot(client: httpx.Client, *, max_age: timedelta) -> Quote:
    try:
        response = client.get(
            QUOTE_URL,
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(8.0, connect=4.0),
            follow_redirects=False,
        )
    except httpx.TransportError:
        raise GoldApiError("gold_api_unavailable", "Gold API could not be reached") from None

    if response.status_code == 429:
        raise GoldApiError(
            "gold_api_rate_limited",
            "Gold API rate limit reached",
            retry_after=retry_delay(response.headers.get("Retry-After", "")),
        )
    if response.status_code != 200:
        raise GoldApiError("gold_api_unavailable", f"Gold API returned HTTP {response.status_code}")

    retrieved_at = datetime.now(UTC)
    try:
        payload = response.json(parse_float=Decimal)
        quote = _parse_quote(payload, retrieved_at)
    except (ValueError, InvalidOperation, OverflowError):
        raise GoldApiError("gold_api_invalid_payload", "Gold API did not return a usable XAU/USD spot quote") from None
    if retrieved_at - quote.observed_at > max_age:
        raise GoldApiError("gold_api_stale", "Gold API XAU/USD quote is stale")
    return quote


def _parse_quote(payload: object, retrieved_at: datetime) -> Quote:
    if not isinstance(payload, dict) or payload.get("symbol") != "XAU" or payload.get("currency") != Currency.USD:
        raise ValueError("Expected an XAU/USD quote")
    price = payload.get("price")
    updated_at = payload.get("updatedAt")
    if type(price) not in (int, Decimal) or not isinstance(updated_at, str):
        raise ValueError("Expected a numeric price and ISO timestamp")
    amount = Decimal(price)
    if not amount.is_finite() or not 0 < amount < Decimal("1e20"):
        raise ValueError("Price is outside the supported range")
    with localcontext(Context(prec=30)):
        normalized = amount.quantize(Decimal("0.0000000001"))
    if normalized != amount:
        raise ValueError("Price exceeds the supported precision")
    return Quote(
        instrument=Instrument.XAU_SPOT,
        price=normalized,
        currency=Currency.USD,
        unit=Unit.TROY_OUNCE,
        kind=QuoteKind.INDICATIVE,
        provider=PROVIDER_CODE,
        observed_at=datetime.fromisoformat(updated_at),
        retrieved_at=retrieved_at,
        is_mock=False,
    )
