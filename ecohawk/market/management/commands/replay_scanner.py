from collections import Counter
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ecohawk.market.arzhaam import PROVIDER_CODE
from ecohawk.market.models import IngestionRun
from ecohawk.market.scanner import SCAN_ASSETS, scan_market


TEHRAN = ZoneInfo("Asia/Tehran")


class Command(BaseCommand):
    help = "Replay the manual scanner on recorded live ingestion runs and report unusual changes."

    def add_arguments(self, parser):
        parser.add_argument("--since", help="Start of replay in ISO 8601 with timezone (inclusive)")
        parser.add_argument("--until", help="End of replay in ISO 8601 with timezone (inclusive)")

    def handle(self, *args, **options):
        bounds = {}
        for option in ("since", "until"):
            if options[option] is None:
                continue
            try:
                date = parse_datetime(options[option])
            except ValueError:
                date = None
            if date is None or timezone.is_naive(date):
                raise CommandError(f"--{option} requires an ISO 8601 timestamp with timezone")
            bounds[option] = date

        until = bounds.get("until", timezone.now())
        since = bounds.get("since")
        if since is not None and since > until:
            raise CommandError("--since must be at or before --until")

        runs = IngestionRun.objects.filter(
            provider_id=PROVIDER_CODE, provider__is_mock=False, new_quotes__gt=0, completed_at__lte=until,
        )
        if since is not None:
            runs = runs.filter(completed_at__gte=since)
        times = runs.order_by("completed_at").values_list("completed_at", flat=True).distinct()
        checked = {asset: Counter() for asset in SCAN_ASSETS}
        valid_windows = {asset: set() for asset in SCAN_ASSETS}
        unusual_windows = {asset: set() for asset in SCAN_ASSETS}

        checkpoints = 0
        for at in times.iterator():
            checkpoints += 1
            for asset, result in scan_market(at, is_mock=False).items():
                checked[asset][result.status] += 1
                if result.status not in ("typical", "unusual"):
                    continue
                start = result.previous.observed_at
                end = result.latest.observed_at
                window = (start, end)
                valid_windows[asset].add(window)
                if result.status != "unusual" or window in unusual_windows[asset]:
                    continue
                unusual_windows[asset].add(window)
                self.stdout.write(
                    f"{result.latest.unit.value} | detected {at.astimezone(TEHRAN):%Y-%m-%d %H:%M:%S %z} | "
                    f"quote window {start.astimezone(TEHRAN):%m-%d %H:%M} to {end.astimezone(TEHRAN):%m-%d %H:%M} | "
                    f"change {result.change:+.2f}% | median {result.typical:+.2f}% | "
                    f"limit {result.limit:.2f} pp | baseline {result.baseline_count}"
                )

        self.stdout.write(f"Checked {checkpoints} ingestion checkpoints. Times are Asia/Tehran.")
        for asset in SCAN_ASSETS:
            statuses = ", ".join(f"{status}={count}" for status, count in sorted(checked[asset].items())) or "none"
            self.stdout.write(
                f"{asset.value} | valid windows {len(valid_windows[asset])} | "
                f"unusual windows {len(unusual_windows[asset])} | checks {statuses}"
            )
