from django.db import models

from ecohawk.valuation import Currency, Instrument, Quote, QuoteKind, Unit


class MarketInstrument(models.Model):
    code = models.CharField(max_length=32, primary_key=True, choices=[(item.value, item.name) for item in Instrument])
    name = models.CharField(max_length=100)

    def __str__(self) -> str:
        return self.name


class Provider(models.Model):
    code = models.SlugField(max_length=50, primary_key=True)
    name = models.CharField(max_length=100)
    is_mock = models.BooleanField()

    def __str__(self) -> str:
        return self.name


class IngestionFeed(models.TextChoices):
    RADAR = "radar", "Gold radar"
    CURRENCIES = "currencies", "Currencies and crypto"


class CoinAlert(models.Model):
    chat_id = models.BigIntegerField()
    is_mock = models.BooleanField()
    threshold = models.DecimalField(max_digits=8, decimal_places=2)
    enabled = models.BooleanField(default=True)
    was_above = models.BooleanField(null=True, default=None)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("chat_id", "is_mock"), name="market_coin_alert_chat_mode")]


class CoinAlertEvent(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    alert = models.ForeignKey(CoinAlert, on_delete=models.PROTECT)
    threshold = models.DecimalField(max_digits=8, decimal_places=2)
    premium = models.CharField(max_length=90)
    detected_at = models.DateTimeField()
    available_at = models.DateTimeField()
    status = models.CharField(max_length=9, choices=Status, default=Status.PENDING)

    class Meta:
        indexes = [models.Index(fields=("status", "available_at"), name="market_coin_alert_delivery_idx")]


class ScanSubscription(models.Model):
    chat_id = models.BigIntegerField()
    is_mock = models.BooleanField()
    enabled_since = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("chat_id", "is_mock"), name="market_scan_subscription_mode")]


class HuntTarget(models.Model):
    subscription = models.ForeignKey(ScanSubscription, on_delete=models.CASCADE, related_name="hunt_targets")
    instrument = models.CharField(max_length=32, choices=[(item.value, item.name) for item in Instrument])
    enabled_since = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("subscription", "instrument"), name="market_hunt_subscription_asset")]


class ScanNotification(models.Model):
    subscription = models.ForeignKey(ScanSubscription, on_delete=models.PROTECT)
    instrument = models.CharField(max_length=32)
    start = models.DateTimeField()
    end = models.DateTimeField()
    change = models.CharField(max_length=90)
    typical = models.CharField(max_length=90)
    limit = models.CharField(max_length=90)
    available_at = models.DateTimeField()
    status = models.CharField(max_length=9, choices=CoinAlertEvent.Status, default=CoinAlertEvent.Status.PENDING)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("subscription", "instrument", "start", "end"), name="market_scan_notification_window")]
        indexes = [models.Index(fields=("status", "available_at"), name="market_scan_delivery_idx")]


class WatchlistEntry(models.Model):
    chat_id = models.BigIntegerField()
    is_mock = models.BooleanField()
    instrument = models.CharField(max_length=32, choices=[(item.value, item.name) for item in Instrument])

    class Meta:
        constraints = [models.UniqueConstraint(fields=("chat_id", "is_mock", "instrument"), name="market_watchlist_chat_mode_asset")]


class GroupRateBoard(models.Model):
    chat_id = models.BigIntegerField(unique=True)
    is_mock = models.BooleanField()
    message_id = models.BigIntegerField()
    instruments = models.JSONField()
    last_text = models.TextField()


class TelegramUser(models.Model):
    telegram_user_id = models.PositiveBigIntegerField("شناسهٔ تلگرام")
    username = models.CharField("یوزرنیم", max_length=64, blank=True)
    is_mock = models.BooleanField("حالت آزمایشی")
    first_started_at = models.DateTimeField("زمان اولین ثبت", auto_now_add=True)

    class Meta:
        verbose_name = "کاربر تلگرام"
        verbose_name_plural = "کاربران تلگرام"
        constraints = [
            models.UniqueConstraint(fields=("telegram_user_id", "is_mock"), name="market_telegram_user_mode"),
        ]


class IngestionRun(models.Model):
    provider = models.ForeignKey(Provider, on_delete=models.PROTECT)
    feed = models.CharField(max_length=16, choices=IngestionFeed, default=IngestionFeed.RADAR)
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    next_attempt_at = models.DateTimeField()
    provider_retry_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=32, default="started")
    new_quotes = models.PositiveSmallIntegerField(default=0)
    fallback_ounce = models.ForeignKey("QuoteObservation", on_delete=models.PROTECT, null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=("provider", "feed", "-started_at"), name="market_ingestion_feed_idx")]


class QuoteObservation(models.Model):
    instrument = models.ForeignKey(MarketInstrument, on_delete=models.PROTECT)
    provider = models.ForeignKey(Provider, on_delete=models.PROTECT)
    source_key = models.CharField(max_length=128)
    price = models.DecimalField(max_digits=30, decimal_places=10)
    currency = models.CharField(max_length=8, choices=[(item.value, item.name) for item in Currency])
    unit = models.CharField(max_length=16, choices=[(item.value, item.name) for item in Unit])
    kind = models.CharField(max_length=12, choices=[(item.value, item.name) for item in QuoteKind])
    observed_at = models.DateTimeField()
    retrieved_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("provider", "instrument", "source_key"), name="market_quote_source_key"),
            models.CheckConstraint(condition=models.Q(price__gt=0), name="market_quote_price_positive"),
            models.CheckConstraint(
                condition=models.Q(observed_at__lte=models.F("retrieved_at")), name="market_quote_time_order"
            ),
        ]
        indexes = [
            models.Index(fields=("provider", "instrument", "-observed_at", "-retrieved_at"), name="market_quote_latest_idx"),
        ]

    def as_quote(self) -> Quote:
        return Quote(
            instrument=Instrument(self.instrument_id),
            price=self.price,
            currency=Currency(self.currency),
            unit=Unit(self.unit),
            kind=QuoteKind(self.kind),
            provider=self.provider_id,
            observed_at=self.observed_at,
            retrieved_at=self.retrieved_at,
            is_mock=self.provider.is_mock,
        )
