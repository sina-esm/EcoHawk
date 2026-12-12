from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ecohawk.market.services import store_demo_snapshot


class Command(BaseCommand):
    help = "Store one minute of explicitly labeled mock market prices."

    def add_arguments(self, parser):
        parser.add_argument("--at", help="Simulated current time in ISO 8601 with a timezone.")
        parser.add_argument("--with-crypto", action="store_true", help="Include sample cryptocurrency prices.")

    def handle(self, *args, **options):
        try:
            at = parse_datetime(options["at"]) if options["at"] else timezone.now()
            if at is None or timezone.is_naive(at):
                raise ValueError("--at must be an ISO 8601 timestamp with a timezone")
            created_count = store_demo_snapshot(at, with_crypto=options["with_crypto"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Stored {created_count} new mock observations."))
