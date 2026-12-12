"""Compare a recent hourly price change with the asset's own recent history."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from statistics import median

from ecohawk.valuation import Instrument, Quote

from .services import load_quote_series


SCAN_ASSETS = (Instrument.BTC_IRAN, Instrument.USDT_IRAN, Instrument.USD_FREE_MARKET)
LOOKBACK = timedelta(days=7)
HOUR = timedelta(hours=1)
SAMPLE_TOLERANCE = timedelta(minutes=15)
MAX_AGE = timedelta(minutes=90)
MIN_BASELINE = 12


@dataclass(frozen=True)
class ScanResult:
    status: str
    latest: Quote | None = None
    previous: Quote | None = None
    change: Decimal | None = None
    typical: Decimal | None = None
    limit: Decimal | None = None
    baseline_count: int = 0


def scan_market(
    as_of: datetime, *, is_mock: bool | None = None, instruments: tuple[Instrument, ...] = SCAN_ASSETS,
) -> dict[Instrument, ScanResult]:
    return {
        instrument: scan_series(load_quote_series(instrument, as_of=as_of, window=LOOKBACK, is_mock=is_mock), as_of=as_of)
        for instrument in instruments
    }


def scan_series(quotes: tuple[Quote, ...], *, as_of: datetime) -> ScanResult:
    if not quotes:
        return ScanResult("missing")
    latest = quotes[-1]
    if as_of - latest.observed_at > MAX_AGE:
        return ScanResult("stale", latest)

    times = [quote.observed_at for quote in quotes]
    samples = [latest]
    for offset in range(1, LOOKBACK // HOUR + 1):
        target = latest.observed_at - offset * HOUR
        index = bisect_right(times, target) - 1
        quote = quotes[index] if index >= 0 else None
        samples.append(quote if quote and target - quote.observed_at <= SAMPLE_TOLERANCE else None)

    previous = samples[1]
    if previous is None:
        return ScanResult("recent_gap", latest)

    with localcontext(prec=50):
        baseline = [
            (new.price - old.price) / old.price * 100
            for new, old in zip(samples[1:], samples[2:])
            if new is not None and old is not None
        ]
        change = (latest.price - previous.price) / previous.price * 100
        if len(baseline) < MIN_BASELINE:
            return ScanResult("insufficient", latest, previous, change, baseline_count=len(baseline))
        typical = median(baseline)
        mad = median(abs(value - typical) for value in baseline)
        limit = max(Decimal("1"), Decimal("5.1891") * mad)
        status = "unusual" if abs(change - typical) >= limit else "typical"
        return ScanResult(status, latest, previous, change, typical, limit, len(baseline))
