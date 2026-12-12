"""Persist opt-in notifications for unusual scanner windows."""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from ecohawk.valuation import Instrument

from .models import CoinAlertEvent, HuntTarget, ScanNotification, ScanSubscription
from .scanner import MAX_AGE, SCAN_ASSETS, scan_market


Status = CoinAlertEvent.Status
HUNT_ELIGIBLE = Exists(HuntTarget.objects.filter(
    subscription_id=OuterRef("subscription_id"), instrument=OuterRef("instrument"),
    enabled_since__lte=OuterRef("available_at"),
))
ELIGIBLE_DELIVERY = (
    Q(instrument__in=SCAN_ASSETS, subscription__enabled_since__lte=F("available_at"))
    | Q(HUNT_ELIGIBLE)
)


def scan_alert_enabled(chat_id: int) -> bool:
    return ScanSubscription.objects.filter(
        chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock", enabled_since__isnull=False,
    ).exists()


@transaction.atomic
def configure_scan_alert(chat_id: int, enabled: bool) -> None:
    subscription, _ = ScanSubscription.objects.select_for_update().get_or_create(
        chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock",
    )
    if enabled == (subscription.enabled_since is not None):
        return
    subscription.enabled_since = timezone.now() if enabled else None
    subscription.save(update_fields=("enabled_since",))
    if not enabled:
        cancel_inactive_notifications(subscription)


def active_hunts(chat_id: int) -> tuple[Instrument, ...]:
    instruments = HuntTarget.objects.filter(
        subscription__chat_id=chat_id, subscription__is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock",
    ).order_by("pk").values_list("instrument", flat=True)
    return tuple(Instrument(instrument) for instrument in instruments)


@transaction.atomic
def configure_hunt(chat_id: int, instrument: Instrument | None, *, enabled: bool = True) -> None:
    subscription, _ = ScanSubscription.objects.select_for_update().get_or_create(
        chat_id=chat_id, is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock",
    )
    targets = subscription.hunt_targets
    if instrument is not None and enabled:
        targets.get_or_create(instrument=instrument, defaults={"enabled_since": timezone.now()})
        return
    selected = targets.all() if instrument is None else targets.filter(instrument=instrument)
    selected.delete()
    cancel_inactive_notifications(subscription)


def cancel_inactive_notifications(subscription: ScanSubscription) -> None:
    ScanNotification.objects.filter(subscription=subscription, status=Status.PENDING).exclude(
        ELIGIBLE_DELIVERY,
    ).update(status=Status.CANCELLED)


@transaction.atomic
def evaluate_scan_alerts() -> None:
    subscriptions = list(ScanSubscription.objects.select_for_update().filter(
        Q(enabled_since__isnull=False) | Q(Exists(HuntTarget.objects.filter(subscription_id=OuterRef("pk")))),
        is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock",
    ).order_by("pk").prefetch_related("hunt_targets"))
    if not subscriptions:
        return
    now = timezone.now()
    hunts_by_subscription = {
        subscription.pk: {Instrument(target.instrument): target.enabled_since for target in subscription.hunt_targets.all()}
        for subscription in subscriptions
    }
    hunt_assets = tuple(dict.fromkeys(instrument for hunts in hunts_by_subscription.values() for instrument in hunts))
    instruments = tuple(dict.fromkeys((*SCAN_ASSETS, *hunt_assets))) if any(
        subscription.enabled_since for subscription in subscriptions
    ) else hunt_assets
    results = scan_market(now) if instruments == SCAN_ASSETS else scan_market(now, instruments=instruments)
    for instrument, result in results.items():
        if result.status != "unusual":
            continue
        for subscription in subscriptions:
            general = instrument in SCAN_ASSETS and subscription.enabled_since
            hunt = hunts_by_subscription[subscription.pk].get(instrument)
            if not any(start and start <= result.latest.retrieved_at for start in (general, hunt)):
                continue
            ScanNotification.objects.get_or_create(
                subscription=subscription, instrument=instrument,
                start=result.previous.observed_at, end=result.latest.observed_at,
                defaults={"change": str(result.change), "typical": str(result.typical),
                          "limit": str(result.limit), "available_at": now},
            )


def claim_scan_notification() -> ScanNotification | None:
    now = timezone.now()
    pending = ScanNotification.objects.filter(
        subscription__is_mock=settings.ECOHAWK_RADAR_SOURCE == "mock", status=Status.PENDING,
    )
    pending.filter(end__lt=now - MAX_AGE).update(status=Status.CANCELLED)
    ready = pending.filter(ELIGIBLE_DELIVERY, available_at__lte=now)
    event = ready.select_related("subscription").annotate(is_hunt=HUNT_ELIGIBLE).order_by("available_at", "pk").first()
    if event and ready.filter(pk=event.pk).update(status=Status.CLAIMED):
        return event
    return None


def finish_scan_notification(event_id: int, status: str, *, retry_after: int | None = None) -> None:
    event = ScanNotification.objects.filter(pk=event_id, status=Status.CLAIMED)
    if retry_after is None:
        event.update(status=status)
        return
    when = timezone.now() + timedelta(seconds=retry_after)
    if not event.filter(ELIGIBLE_DELIVERY, end__gte=when - MAX_AGE).update(
        status=Status.PENDING, available_at=when,
    ):
        event.update(status=Status.CANCELLED)
