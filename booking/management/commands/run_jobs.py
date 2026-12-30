from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils.dateparse import parse_datetime


class Command(BaseCommand):
    help = "Run scheduled jobs: waitlist processing, then appointment reminders."

    def add_arguments(self, parser):
        parser.add_argument(
            "--now",
            dest="now",
            default=None,
            help="Optional ISO-8601 time to pass to both jobs.",
        )

    def handle(self, *args, **options):
        now = options.get("now")
        if isinstance(now, str):
            now = parse_datetime(now)
        common = {"stdout": self.stdout}
        if now is not None:
            common["now"] = now
        call_command("process_waitlist", **common)
        call_command("send_reminders", **common)
