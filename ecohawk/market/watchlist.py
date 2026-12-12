"""Store a private Telegram chat's watched instruments for the selected data mode."""

from django.conf import settings

from ecohawk.valuation import Instrument

from .models import WatchlistEntry


def _entries(chat_id: int):
    return WatchlistEntry.objects.filter(chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock")


def watchlist_instruments(chat_id: int) -> tuple[Instrument, ...]:
    return tuple(Instrument(code) for code in _entries(chat_id).order_by("pk").values_list("instrument", flat=True))


def is_watched(chat_id: int, instrument: Instrument) -> bool:
    return _entries(chat_id).filter(instrument=instrument).exists()


def set_watched(chat_id: int, instrument: Instrument, enabled: bool) -> None:
    if enabled:
        WatchlistEntry.objects.get_or_create(
            chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock", instrument=instrument,
        )
    else:
        _entries(chat_id).filter(instrument=instrument).delete()
