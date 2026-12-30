from django.core.management.base import BaseCommand
from django.utils.dateparse import parse_datetime

from booking import reminders


class Command(BaseCommand):
    help = "Send appointment reminders that are due."

    def add_arguments(self, parser):
        parser.add_argument(
            "--now",
            dest="now",
            default=None,
            help="Optional ISO-8601 time to evaluate reminders at.",
        )

    def handle(self, *args, **options):
        now = options.get("now")
        if isinstance(now, str):
            now = parse_datetime(now)
        summary = reminders.send_due_reminders(now=now)
        self.stdout.write(
            self.style.SUCCESS(
                "Reminders: "
                f"{summary['sent']} sent, "
                f"{summary['failed']} failed, "
                f"{summary['skipped']} skipped."
            )
        )
