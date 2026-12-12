"""Client for the documented Arzhaam latest-rates endpoint."""

from datetime import UTC, datetime, timedelta
from decimal import Context, Decimal, InvalidOperation, localcontext
from time import sleep

import httpx

from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit, ValuationPolicy

from .network import retry_delay


PROVIDER_CODE = "arzhaam"
LATEST_URL = "https://arzhaam.ir/api/rates/latest"
CONVERT_URL = "https://arzhaam.ir/api/rates/convert"
POLL_INTERVAL = timedelta(minutes=3)
VALUATION_POLICY = ValuationPolicy(max_age=timedelta(minutes=15), max_skew=timedelta(minutes=10))
MAX_CACHE_AGE_MS = 300_000
ASSETS = {
    "gold_xau": (Instrument.XAU_SPOT, Unit.TROY_OUNCE),
    "usd": (Instrument.USD_FREE_MARKET, Unit.USD),
    "gold_18": (Instrument.GOLD_18_IRAN, Unit.GRAM),
    "coin_emami": (Instrument.IMAMI_COIN_IRAN, Unit.COIN),
}


class ArzhaamError(Exception):
    def __init__(
        self,
        code: str,
        *,
        retry_after: timedelta = timedelta(),
        transient: bool = False,
        detail: str | None = None,
        partial_quotes: tuple[Quote, ...] = (),
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.transient = transient
        self.detail = detail
        self.partial_quotes = partial_quotes


class InvalidPayload(ArzhaamError):
    def __init__(self, detail: str) -> None:
        super().__init__("provider_invalid_payload", detail=detail)


def fetch_quotes(
    client: httpx.Client,
    api_key: str,
    *,
    assets: dict[str, tuple[Instrument, Unit]] = ASSETS,
) -> tuple[Quote, ...]:
    try:
        return _request_quotes(client, api_key, assets)
    except ArzhaamError as exc:
        if not exc.transient or exc.retry_after:
            raise
    sleep(1)
    return _request_quotes(client, api_key, assets)


def _request_quotes(client: httpx.Client, api_key: str, assets: dict[str, tuple[Instrument, Unit]]) -> tuple[Quote, ...]:
    payload, retrieved_at = _request_json(client, api_key, LATEST_URL, {"assets": ",".join(assets)})
    return _parse_quotes(payload, retrieved_at, assets)


def fetch_toman_quote(client: httpx.Client, api_key: str, asset: str, instrument: Instrument, unit: Unit) -> Quote:
    payload, retrieved_at = _request_json(client, api_key, CONVERT_URL, {"from": asset, "to": "toman", "amount": "1"})
    payload = _validated_live_payload(payload)
    source = payload.get("from")
    if not isinstance(source, dict) or source.get("assetId") != asset or source.get("unit") != unit:
        raise InvalidPayload(f"The conversion response does not identify {asset} and its expected unit")
    price = _price(source.get("priceToman"), asset, multiplier=1)
    if price is None:
        raise ArzhaamError("provider_missing_quotes", detail=f"Missing usable rate for {asset}")
    return _make_quote(asset, instrument, unit, Currency.TOMAN, price, source.get("updatedAt"), retrieved_at)


def _request_json(client: httpx.Client, api_key: str, url: str, params: dict[str, str]) -> tuple[object, datetime]:
    try:
        response = client.get(
            url,
            params=params,
            headers={"X-App-Key": api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(8.0, connect=4.0),
            follow_redirects=False,
        )
    except httpx.TransportError:
        raise ArzhaamError("provider_unavailable", transient=True) from None

    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After") or response.headers.get("X-RateLimit-Reset", "")
        raise ArzhaamError("provider_rate_limited", retry_after=retry_delay(retry_after))
    if response.status_code in (401, 402, 403):
        raise ArzhaamError("provider_access_denied")
    if response.status_code in (500, 502, 503, 504):
        retry_after = retry_delay(response.headers.get("Retry-After", ""))
        raise ArzhaamError("provider_unavailable", retry_after=retry_after, transient=True)
    if response.status_code != 200:
        raise ArzhaamError("provider_unavailable")
    try:
        payload = response.json(parse_float=Decimal)
    except (ValueError, InvalidOperation):
        raise InvalidPayload("HTTP 200 response is not valid JSON") from None
    return payload, datetime.now(UTC)


def _validated_live_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise InvalidPayload("Response root is not a JSON object")
    if not isinstance(payload.get("meta"), dict):
        raise InvalidPayload("Missing or invalid meta object")
    meta = payload["meta"]
    batch_currency = meta.get("currency")
    if batch_currency not in (Currency.TOMAN, None):
        raise InvalidPayload("meta.currency declares an unsupported batch currency")
    if meta.get("source") == "stale":
        raise ArzhaamError("provider_stale")
    if meta.get("source") != "live":
        raise InvalidPayload("meta.source is missing or is not live or stale")
    cache_age = meta.get("cacheAgeMs")
    if type(cache_age) not in (int, Decimal) or not Decimal(cache_age).is_finite() or cache_age < 0:
        raise InvalidPayload("meta.cacheAgeMs is missing or is not a finite nonnegative number")
    if cache_age > MAX_CACHE_AGE_MS:
        raise ArzhaamError("provider_stale")
    return payload


def _parse_quotes(payload: object, retrieved_at: datetime, assets: dict[str, tuple[Instrument, Unit]]) -> tuple[Quote, ...]:
    payload = _validated_live_payload(payload)
    batch_currency = payload["meta"].get("currency")
    if not isinstance(payload.get("rates"), list):
        raise InvalidPayload("Missing or invalid rates array")

    quotes = {}
    seen = set()
    for row in payload["rates"]:
        if not isinstance(row, dict) or not isinstance(row.get("assetId"), str):
            raise InvalidPayload("A row in rates has no valid assetId")
        asset = row["assetId"]
        if asset not in assets:
            raise InvalidPayload("The rates array contains an unrequested assetId")
        if asset in seen:
            raise InvalidPayload(f"{asset} appears more than once in rates")
        seen.add(asset)
        instrument, unit = assets[asset]
        # Untagged Arzhaam batches use native units: USD for spot gold and
        # thousands of toman for the coin. An explicit toman tag marks normalized rates.
        currency = Currency.USD if batch_currency is None and asset == "gold_xau" else Currency.TOMAN
        multiplier = 1000 if batch_currency is None and asset == "coin_emami" else 1
        price = _price(row.get("price"), asset, multiplier)
        if price is None:
            continue
        quotes[asset] = _make_quote(asset, instrument, unit, currency, price, row.get("updatedAt"), retrieved_at)
    available = tuple(quotes[asset] for asset in assets if asset in quotes)
    if len(available) < len(assets):
        missing = ", ".join(asset for asset in assets if asset not in quotes)
        raise ArzhaamError("provider_missing_quotes", detail=f"Missing usable rates for {missing}", partial_quotes=available)
    return available


def _make_quote(
    asset: str,
    instrument: Instrument,
    unit: Unit,
    currency: Currency,
    price: Decimal,
    updated_at: object,
    retrieved_at: datetime,
) -> Quote:
    if not isinstance(updated_at, str):
        raise InvalidPayload(f"{asset}.updatedAt is missing or is not a string")
    try:
        observed_at = datetime.fromisoformat(updated_at)
        if observed_at.utcoffset() is None:
            raise ValueError("Missing offset")
        observed_at = observed_at.astimezone(UTC)
    except (ValueError, OverflowError):
        raise InvalidPayload(f"{asset}.updatedAt is not an ISO 8601 timestamp with a timezone") from None
    if observed_at > retrieved_at:
        raise InvalidPayload(f"{asset}.updatedAt is ahead of the local UTC clock")
    return Quote(
        instrument=instrument,
        price=price,
        currency=currency,
        unit=unit,
        kind=QuoteKind.INDICATIVE,
        provider=PROVIDER_CODE,
        observed_at=observed_at,
        retrieved_at=retrieved_at,
        is_mock=False,
    )


def _price(value: object, asset: str, multiplier: int) -> Decimal | None:
    if not isinstance(value, (int, Decimal)) or isinstance(value, bool):
        raise InvalidPayload(f"{asset}.price is missing or is not numeric")
    price = Decimal(value)
    if not price.is_finite() or price < 0 or price >= Decimal("1e20"):
        raise InvalidPayload(f"{asset}.price is not a finite positive value within the supported range")
    if price == 0:
        return None
    with localcontext(Context(prec=32)):
        scaled = price * multiplier
        if scaled >= Decimal("1e20"):
            raise InvalidPayload(f"{asset}.price exceeds the supported range after normalization")
        stored = scaled.quantize(Decimal("0.0000000001"))
        if stored / multiplier != price:
            raise InvalidPayload(f"{asset}.price exceeds the supported decimal precision")
    return stored
