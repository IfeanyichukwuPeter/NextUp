from django.core.management.base import BaseCommand
from django.utils.dateparse import parse_datetime

from booking import waitlist


class Command(BaseCommand):
    help = "Expire stale waitlist offers and unpaid holds, then offer freed slots onward."

    def add_arguments(self, parser):
        parser.add_argument(
            "--now",
            dest="now",
            default=None,
            help="Optional ISO-8601 time to evaluate expiry at.",
        )

    def handle(self, *args, **options):
        now = options.get("now")
        if isinstance(now, str):
            now = parse_datetime(now)
        summary = waitlist.process_expired(now=now)
        self.stdout.write(
            self.style.SUCCESS(
                "Processed waitlist: "
                f"{summary['expired_offers']} expired offer(s), "
                f"{summary['expired_holds']} expired hold(s)."
            )
        )
