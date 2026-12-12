import os
from time import sleep

import httpx
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from ecohawk.market.ingestion import poll_arzhaam
from ecohawk.market.models import IngestionFeed


class Command(BaseCommand):
    help = "Fetch the gold radar or the hourly fiat and crypto feed. Use --watch to keep polling."

    def add_arguments(self, parser):
        parser.add_argument("--feed", choices=IngestionFeed.values, default=IngestionFeed.RADAR)
        parser.add_argument("--watch", action="store_true", help="Continue polling at the provider's recorded interval.")

    def handle(self, *args, **options):
        api_key = os.getenv("ARZHAM_API_KEY", "").strip()
        if not api_key:
            raise CommandError("Set ARZHAM_API_KEY in the environment before fetching Arzhaam rates")
        feed = options["feed"]
        label = "Arzhaam" if feed == IngestionFeed.RADAR else "Arzhaam currencies"
        watch = options["watch"]
        with httpx.Client() as client:
            try:
                while True:
                    if watch:
                        close_old_connections()
                    result = poll_arzhaam(client, api_key, feed=feed)
                    message = (
                        f"{label} {result.status}: {result.new_quotes} new observations. "
                        f"Next attempt at {result.next_attempt_at.isoformat()}."
                    )
                    if result.detail:
                        message += f" Reason: {result.detail}."
                    if result.fallback_provider:
                        message += f" XAU source: {result.fallback_provider}."
                    if result.status in {"ok", "deferred", "superseded"}:
                        self.stdout.write(message)
                    elif watch:
                        self.stderr.write(message)
                    else:
                        raise CommandError(message)
                    if not watch:
                        return
                    sleep(max(1, (result.next_attempt_at - timezone.now()).total_seconds()))
            except KeyboardInterrupt:
                return
