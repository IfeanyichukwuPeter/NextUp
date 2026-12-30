from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from booking import demo


class Command(BaseCommand):
    help = "Seed the demo dataset (requires DEMO_MODE)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Wipe all booking data before creating the demo dataset.",
        )
        parser.add_argument(
            "--now",
            dest="now",
            default=None,
            help="Optional ISO-8601 time to use as the seed timestamp.",
        )

    def handle(self, *args, **options):
        if not getattr(settings, "DEMO_MODE", False):
            raise CommandError("seed_demo refuses to run unless DEMO_MODE is enabled.")

        now = options.get("now")
        if isinstance(now, str):
            now = parse_datetime(now)
        if now is None:
            now = timezone.now()

        summary = demo.seed_demo(reset=options["reset"], now=now)
        self.stdout.write(
            self.style.SUCCESS(
                "Seeded demo data: "
                f"{summary['services']} service(s), "
                f"{summary['staff']} staff, "
                f"{summary['customers']} customer(s), "
                f"{summary['appointments']} appointment(s), "
                f"{summary['waitlist']} waitlist entr(y/ies). "
                f"Login: {demo.DEMO_USERNAME} / {demo.DEMO_PASSWORD}"
            )
        )
