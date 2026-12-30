from django.core.management.base import BaseCommand

from booking import waitlist


class Command(BaseCommand):
    help = "Expire stale waitlist offers and unpaid holds, then offer freed slots onward."

    def handle(self, *args, **options):
        summary = waitlist.process_expired()
        self.stdout.write(
            self.style.SUCCESS(
                "Processed waitlist: "
                f"{summary['expired_offers']} expired offer(s), "
                f"{summary['expired_holds']} expired hold(s)."
            )
        )
