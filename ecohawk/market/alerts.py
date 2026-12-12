"""Evaluate coin premium thresholds and persist notification state."""

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ecohawk.valuation import Instrument, ValuationUnavailable

from .models import CoinAlert, CoinAlertEvent
from .services import load_radar


def parse_threshold(text: str) -> Decimal:
    try:
        value = Decimal(text.replace("٫", ".").rstrip("%٪"))
    except InvalidOperation:
        raise ValueError("Invalid threshold") from None
    if not value.is_finite() or value.copy_abs() > Decimal("999999.99") or value != value.quantize(Decimal("0.01")):
        raise ValueError("Invalid threshold")
    return value


def current_alert(chat_id: int) -> CoinAlert | None:
    return CoinAlert.objects.filter(chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock").first()


@transaction.atomic
def configure_alert(chat_id: int, threshold: Decimal | None) -> None:
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    if threshold is None:
        alert = CoinAlert.objects.select_for_update().filter(chat_id=chat_id, is_mock=is_mock).first()
        if alert is None:
            return
        alert.enabled = False
        alert.save(update_fields=("enabled",))
    else:
        alert, _ = CoinAlert.objects.select_for_update().get_or_create(
            chat_id=chat_id, is_mock=is_mock, defaults={"threshold": threshold}
        )
        if alert.enabled and alert.threshold == threshold:
            return
        alert.threshold = threshold
        alert.enabled = True
        alert.was_above = None
        alert.save(update_fields=("threshold", "enabled", "was_above"))
    CoinAlertEvent.objects.filter(alert=alert, status=CoinAlertEvent.Status.PENDING).update(
        status=CoinAlertEvent.Status.CANCELLED
    )


def crosses_threshold(was_above: bool | None, above: bool) -> bool:
    return was_above is False and above


@transaction.atomic
def evaluate_alerts() -> int:
    is_mock = settings.ECOHAWK_RADAR_SOURCE == "mock"
    alerts = list(CoinAlert.objects.select_for_update().filter(is_mock=is_mock, enabled=True).order_by("pk"))
    if not alerts:
        return 0
    try:
        valuation = load_radar().value(Instrument.IMAMI_COIN_IRAN)
    except ValuationUnavailable:
        return 0
    created = 0
    for alert in alerts:
        above = valuation.premium_percent >= alert.threshold
        if crosses_threshold(alert.was_above, above):
            CoinAlertEvent.objects.create(
                alert=alert, threshold=alert.threshold, premium=str(valuation.premium_percent),
                detected_at=valuation.as_of, available_at=valuation.as_of,
            )
            created += 1
        if alert.was_above != above:
            alert.was_above = above
            alert.save(update_fields=("was_above",))
    return created


def claim_notification() -> CoinAlertEvent | None:
    pending = CoinAlertEvent.objects.filter(
        status=CoinAlertEvent.Status.PENDING, available_at__lte=timezone.now(),
        alert__is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock", alert__enabled=True,
    )
    event = pending.select_related("alert").order_by("available_at", "pk").first()
    if event and pending.filter(pk=event.pk).update(status=CoinAlertEvent.Status.CLAIMED):
        return event
    return None


def finish_notification(event_id: int, status: str, *, retry_after: int | None = None) -> None:
    fields = {"status": status}
    if retry_after is not None:
        fields["available_at"] = timezone.now() + timedelta(seconds=retry_after)
    CoinAlertEvent.objects.filter(pk=event_id, status=CoinAlertEvent.Status.CLAIMED).update(**fields)
