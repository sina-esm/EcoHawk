from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ecohawk.market.alerts import crosses_threshold, parse_threshold
from ecohawk.market.models import IngestionFeed, IngestionRun
from ecohawk.market.services import load_radar
from ecohawk.valuation import Instrument, ValuationUnavailable


class Command(BaseCommand):
    help = "Replay a coin premium threshold on recorded radar runs without sending messages."

    def add_arguments(self, parser):
        parser.add_argument("threshold")
        parser.add_argument("--since", required=True, help="ISO 8601 timestamp with timezone")

    def handle(self, *args, **options):
        try:
            threshold = parse_threshold(options["threshold"])
            since = parse_datetime(options["since"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if since is None or timezone.is_naive(since):
            raise CommandError("--since requires an ISO 8601 timestamp with timezone")

        times = IngestionRun.objects.filter(
            feed=IngestionFeed.RADAR, provider__is_mock=False, status="ok",
            completed_at__gte=since, completed_at__lte=timezone.now(),
        ).order_by("completed_at").values_list("completed_at", flat=True).distinct()
        previous = None
        valid = crossings = 0
        for at in times.iterator():
            try:
                result = load_radar(as_of=at, is_mock=False).value(Instrument.IMAMI_COIN_IRAN)
            except ValuationUnavailable:
                continue
            valid += 1
            above = result.premium_percent >= threshold
            if crosses_threshold(previous, above):
                crossings += 1
                self.stdout.write(f"{at.isoformat()} {result.premium_percent:+.2f}%")
            previous = above
        self.stdout.write(f"Checked {valid} valid valuations. Detected {crossings} crossings.")
