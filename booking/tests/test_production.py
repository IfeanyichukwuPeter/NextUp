import os
import subprocess
import sys
import textwrap
import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from booking.demo import (
    DEMO_MAX_AGE,
    DEMO_PASSWORD,
    DEMO_PUBLIC_MAX_AGE,
    DEMO_USERNAME,
)
from booking.models import (
    Appointment,
    AppointmentStatus,
    Customer,
    DemoState,
    Service,
    Staff,
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
)
from booking.services import BookingError, create_hold

BASE_DIR = Path(__file__).resolve().parent.parent.parent
LAGOS = ZoneInfo("Africa/Lagos")
NOW = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
START = NOW + timedelta(hours=2)


class SafeDefaultsTests(SimpleTestCase):
    def test_code_defaults_are_safe_without_env_file_values(self):
        script = textwrap.dedent(
            """
            import os
            import dotenv

            # Ignore any developer .env file so this checks the code defaults.
            dotenv.load_dotenv = lambda *args, **kwargs: False
            for name in (
                "DEBUG",
                "FAKE_PAYMENTS_ENABLED",
                "DEMO_MODE",
                "DATABASE_URL",
            ):
                os.environ.pop(name, None)
            os.environ["SECRET_KEY"] = "test-only-secret-key"

            import config.settings as settings

            print(
                settings.DEBUG,
                settings.FAKE_PAYMENTS_ENABLED,
                settings.DEMO_MODE,
                settings.DATABASES["default"]["ENGINE"],
            )
            """
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(BASE_DIR)
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        values = result.stdout.strip().split()
        self.assertEqual(values[:3], ["False", "False", "False"])
        self.assertTrue(values[3].endswith("sqlite3"))

    def test_missing_secret_key_fails_when_debug_is_false(self):
        script = textwrap.dedent(
            """
            import os
            import dotenv

            dotenv.load_dotenv = lambda *args, **kwargs: False
            os.environ.pop("DEBUG", None)
            os.environ.pop("SECRET_KEY", None)
            os.environ.pop("DJANGO_SECRET_KEY", None)

            try:
                import config.settings
            except Exception as exc:
                print(type(exc).__name__)
            """
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(BASE_DIR)
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip(), "ImproperlyConfigured")


class DemoTests(TestCase):
    def test_seed_demo_refuses_outside_demo_mode(self):
        with override_settings(DEMO_MODE=False):
            with self.assertRaises(CommandError):
                call_command("seed_demo", "--reset")
        self.assertFalse(Service.objects.exists())
        self.assertFalse(get_user_model().objects.filter(username=DEMO_USERNAME).exists())

    @override_settings(DEMO_MODE=True)
    def test_seed_demo_reset_wipes_booking_data_and_creates_expected_demo(self):
        old_staff = Staff.objects.create(name="Old Staff")
        old_service = Service.objects.create(
            name="Old Service",
            duration_minutes=30,
            price_kobo=1000,
            deposit_kobo=0,
        )
        old_customer = Customer.objects.create(name="Old Customer", phone="08011111111")
        Appointment.objects.create(
            customer=old_customer,
            staff=old_staff,
            service=old_service,
            start_at=NOW,
            end_at=NOW + timedelta(minutes=30),
            status=AppointmentStatus.CONFIRMED,
            deposit_kobo=0,
            created_at=NOW,
        )

        call_command("seed_demo", "--reset", now=NOW.isoformat())

        self.assertFalse(Service.objects.filter(name="Old Service").exists())
        self.assertFalse(Staff.objects.filter(name="Old Staff").exists())
        self.assertFalse(Customer.objects.filter(name="Old Customer").exists())
        self.assertTrue(Service.objects.exists())
        self.assertTrue(Staff.objects.exists())
        self.assertTrue(Customer.objects.filter(name__startswith="Demo ").exists())
        self.assertTrue(WaitlistEntry.objects.exists())

        appointment_dates = {
            timezone.localtime(appointment.start_at).date()
            for appointment in Appointment.objects.all()
        }
        self.assertIn(NOW.date(), appointment_dates)
        self.assertIn(NOW.date() + timedelta(days=1), appointment_dates)

        user = get_user_model().objects.get(username=DEMO_USERNAME)
        self.assertTrue(user.check_password(DEMO_PASSWORD))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

        state = DemoState.objects.get()
        self.assertEqual(state.last_seeded_at, NOW)

    @override_settings(DEMO_MODE=True)
    def test_demo_user_cannot_open_admin(self):
        call_command("seed_demo", "--reset", now=NOW.isoformat())
        user = get_user_model().objects.get(username=DEMO_USERNAME)
        self.client.force_login(user)

        response = self.client.get("/admin/")
        self.assertIn(response.status_code, (302, 403))
        self.assertNotEqual(response.status_code, 200)

    @override_settings(DEMO_MODE=False)
    def test_demo_features_hidden_when_demo_mode_is_off(self):
        user = get_user_model().objects.create_user(
            username="frontdesk", password="secret-pass"
        )
        self.client.force_login(user)
        response = self.client.get(reverse("schedule"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Demo: use made-up details")
        self.assertNotContains(response, "Run reminders and waitlist now")
        self.assertNotContains(response, "demo12345")

        self.client.logout()
        login_page = self.client.get(reverse("login"))
        self.assertNotContains(login_page, "Demo: use made-up details")
        self.assertNotContains(login_page, "demo12345")

        self.client.force_login(user)
        self.assertEqual(
            self.client.post(reverse("demo_run_jobs")).status_code, 404
        )

    @override_settings(DEMO_MODE=True)
    def test_demo_banner_login_and_run_jobs_button(self):
        call_command("seed_demo", "--reset", now=NOW.isoformat())

        login_page = self.client.get(reverse("login"))
        self.assertContains(login_page, "Demo: use made-up details")
        self.assertContains(login_page, DEMO_USERNAME)
        self.assertContains(login_page, DEMO_PASSWORD)

        self.assertTrue(
            self.client.login(username=DEMO_USERNAME, password=DEMO_PASSWORD)
        )
        schedule = self.client.get(reverse("schedule"))
        self.assertContains(schedule, "Demo: use made-up details")
        self.assertContains(schedule, "Run reminders and waitlist now")

        with mock.patch("booking.views.call_command") as call:
            response = self.client.post(reverse("demo_run_jobs"))
        self.assertEqual(response.status_code, 302)
        call.assert_called_once_with("run_jobs")

        self.client.logout()
        anonymous = self.client.post(reverse("demo_run_jobs"))
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/accounts/login/", anonymous.url)

    @override_settings(DEMO_MODE=True)
    def test_demo_login_reseeds_if_last_seed_is_over_24_hours_old(self):
        old = timezone.now() - DEMO_MAX_AGE - timedelta(hours=1)
        call_command("seed_demo", "--reset", now=old.isoformat())
        state = DemoState.objects.get()
        self.assertEqual(state.last_seeded_at, old)

        self.assertTrue(
            self.client.login(username=DEMO_USERNAME, password=DEMO_PASSWORD)
        )
        state.refresh_from_db()
        self.assertGreater(state.last_seeded_at, old)
        self.assertLessEqual(timezone.now() - state.last_seeded_at, DEMO_MAX_AGE)

    @override_settings(DEMO_MODE=True)
    def test_logged_out_root_shows_public_demo_landing(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "NextUp")
        self.assertContains(
            response, "You're playing the front desk of a made-up salon."
        )
        self.assertContains(response, "Try the demo")
        self.assertContains(response, f'action="{reverse("demo_login")}"')
        self.assertContains(response, 'method="post"')
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertContains(
            response, "https://github.com/IfeanyichukwuPeter/NextUp"
        )
        self.assertNotContains(response, "Reset demo")
        self.assertNotContains(response, "demo12345")

    @override_settings(DEMO_MODE=False)
    def test_logged_out_root_redirects_to_login_when_demo_mode_is_off(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/accounts/login/?next=/")

    @override_settings(DEMO_MODE=True)
    def test_try_demo_reseeds_when_last_seed_is_over_an_hour_old(self):
        old = timezone.now() - DEMO_PUBLIC_MAX_AGE - timedelta(minutes=1)
        call_command("seed_demo", "--reset", now=old.isoformat())
        stale_service = Service.objects.create(
            name="Stale marker",
            duration_minutes=30,
            price_kobo=1000,
            deposit_kobo=0,
        )

        response = self.client.post(reverse("demo_login"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("schedule"))
        self.assertEqual(
            int(self.client.session["_auth_user_id"]),
            get_user_model().objects.get(username=DEMO_USERNAME).pk,
        )
        self.assertFalse(Service.objects.filter(pk=stale_service.pk).exists())
        state = DemoState.objects.get()
        self.assertGreater(state.last_seeded_at, old)
        self.assertLessEqual(
            timezone.now() - state.last_seeded_at, timedelta(minutes=1)
        )
        self.assertEqual(self.client.get("/").status_code, 200)

    @override_settings(DEMO_MODE=True)
    def test_try_demo_keeps_fresh_seed_data(self):
        fresh = timezone.now() - timedelta(minutes=30)
        call_command("seed_demo", "--reset", now=fresh.isoformat())
        marker = Service.objects.create(
            name="Fresh marker",
            duration_minutes=30,
            price_kobo=1000,
            deposit_kobo=0,
        )

        response = self.client.post(reverse("demo_login"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("schedule"))
        self.assertIn("_auth_user_id", self.client.session)
        self.assertTrue(Service.objects.filter(pk=marker.pk).exists())
        state = DemoState.objects.get()
        self.assertEqual(state.last_seeded_at, fresh)

    @override_settings(DEMO_MODE=True)
    def test_try_demo_seeds_from_scratch_and_logs_in_demo_user(self):
        self.assertFalse(DemoState.objects.exists())

        response = self.client.post(reverse("demo_login"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("schedule"))
        self.assertEqual(
            int(self.client.session["_auth_user_id"]),
            get_user_model().objects.get(username=DEMO_USERNAME).pk,
        )
        self.assertTrue(Service.objects.exists())
        self.assertTrue(DemoState.objects.exists())

    @override_settings(DEMO_MODE=True)
    def test_demo_banner_after_entry_and_reset_button(self):
        call_command("seed_demo", "--reset", now=timezone.now().isoformat())

        self.client.post(reverse("demo_login"))
        schedule = self.client.get(reverse("schedule"))

        self.assertContains(
            schedule,
            "Shared demo: others may change this data. Use made-up details.",
        )
        self.assertContains(schedule, "Reset demo")
        self.assertContains(schedule, f'action="{reverse("demo_reset")}"')
        self.assertContains(schedule, "csrfmiddlewaretoken")

    @override_settings(DEMO_MODE=True)
    def test_schedule_shows_three_suggested_demo_actions(self):
        call_command("seed_demo", "--reset", now=timezone.now().isoformat())
        self.client.post(reverse("demo_login"))

        schedule = self.client.get(reverse("schedule"))

        self.assertContains(schedule, "Book with a deposit")
        self.assertContains(schedule, "Join the waitlist")
        self.assertContains(schedule, "Cancel that slot and claim the offer")
        self.assertContains(schedule, f'href="{reverse("waitlist")}"')
        self.assertContains(schedule, "Cancel that slot")

    @override_settings(DEMO_MODE=True)
    def test_reset_demo_requires_login_and_post_and_reseeds(self):
        call_command("seed_demo", "--reset", now=timezone.now().isoformat())
        self.client.logout()

        anonymous = self.client.post(reverse("demo_reset"))
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/accounts/login/", anonymous.url)

        user = get_user_model().objects.create_user(
            username="staff-user", password="secret-pass"
        )
        self.client.force_login(user)
        marker = Service.objects.create(
            name="Reset marker",
            duration_minutes=30,
            price_kobo=1000,
            deposit_kobo=0,
        )

        get_response = self.client.get(reverse("demo_reset"))
        self.assertEqual(get_response.status_code, 405)

        response = self.client.post(reverse("demo_reset"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("schedule"))
        self.assertFalse(Service.objects.filter(pk=marker.pk).exists())
        self.assertTrue(Service.objects.filter(name__startswith="Demo ").exists())

    @override_settings(DEMO_MODE=False)
    def test_demo_login_and_reset_return_404_when_demo_mode_off(self):
        user = get_user_model().objects.create_user(
            username="staff-user", password="secret-pass"
        )
        for authenticated in (False, True):
            if authenticated:
                self.client.force_login(user)
            else:
                self.client.logout()
            for name in ("demo_login", "demo_reset"):
                with self.subTest(name=name, authenticated=authenticated):
                    self.assertEqual(
                        self.client.get(reverse(name)).status_code, 404
                    )
                    self.assertEqual(
                        self.client.post(reverse(name)).status_code, 404
                    )

    @override_settings(DEMO_MODE=True)
    def test_seeded_future_slot_and_waitlist_support_cancel_then_claim_any_time(self):
        for hour, minute in ((0, 5), (9, 0), (23, 30)):
            with self.subTest(hour=hour, minute=minute):
                moment = datetime(2030, 1, 10, hour, minute, tzinfo=LAGOS)
                call_command("seed_demo", "--reset", now=moment.isoformat())
                today = timezone.localtime(moment).date()
                appointment = None
                for candidate in Appointment.objects.filter(
                    status=AppointmentStatus.CONFIRMED,
                    start_at__gt=moment,
                ).select_related("service", "staff").order_by("start_at", "pk"):
                    day = timezone.localtime(candidate.start_at).date()
                    if day <= today:
                        continue
                    matching = WaitlistEntry.objects.filter(
                        status=WaitlistEntryStatus.WAITING,
                        date=day,
                        service=candidate.service,
                    )
                    if matching.filter(staff__isnull=True).exists() or matching.filter(
                        staff=candidate.staff
                    ).exists():
                        appointment = candidate
                        break
                self.assertIsNotNone(appointment)
                self.assertGreater(appointment.start_at, moment)
                self.assertGreaterEqual(
                    appointment.start_at - moment, timedelta(minutes=30)
                )

                user = get_user_model().objects.get(username=DEMO_USERNAME)
                self.client.force_login(user)
                cancel_response = self.client.post(
                    reverse("appointment_cancel", kwargs={"pk": appointment.pk})
                )
                self.assertEqual(cancel_response.status_code, 302)
                offer = WaitlistOffer.objects.filter(
                    start_at=appointment.start_at
                ).first()
                self.assertIsNotNone(offer)

                claim_response = self.client.post(
                    reverse("waitlist_offer_claim", kwargs={"token": offer.token})
                )
                self.assertEqual(claim_response.status_code, 302)
                offer.appointment.refresh_from_db()
                self.assertIn(
                    offer.appointment.status,
                    {AppointmentStatus.CONFIRMED, AppointmentStatus.HELD},
                )
                self.client.logout()

    @override_settings(DEMO_MODE=True)
    def test_demo_toast_shows_once_per_session(self):
        user = get_user_model().objects.create_user(
            username="frontdesk", password="secret-pass"
        )
        self.client.force_login(user)

        first = self.client.get(reverse("schedule"))
        self.assertContains(first, "Demo mode: shared data, use made-up details.")
        self.assertContains(first, 'role="status"')

        second = self.client.get(reverse("schedule"))
        self.assertNotContains(
            second, "Demo mode: shared data, use made-up details."
        )


@override_settings(DEBUG=False)
class ProductionSettingsTests(SimpleTestCase):
    def test_proxy_ssl_header_and_secure_cookies_are_set(self):
        self.assertEqual(
            settings.SECURE_PROXY_SSL_HEADER, ("HTTP_X_FORWARDED_PROTO", "https")
        )
        self.assertTrue(settings.SESSION_COOKIE_SECURE)
        self.assertTrue(settings.CSRF_COOKIE_SECURE)
        self.assertTrue(str(settings.STATIC_ROOT).endswith("staticfiles"))


def _is_postgres():
    return connection.vendor == "postgresql"


@skipUnless(_is_postgres(), "Row-lock concurrency test requires PostgreSQL.")
class PostgresDoubleBookingTests(TransactionTestCase):
    reset_sequences = True

    def test_two_threads_cannot_both_hold_the_same_slot(self):
        customer_one = Customer.objects.create(name="First", phone="08011111111")
        customer_two = Customer.objects.create(name="Second", phone="08022222222")
        staff = Staff.objects.create(name="Tola")
        service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=150000,
            deposit_kobo=50000,
        )

        barrier = threading.Barrier(2)
        results = []
        unexpected_errors = []

        def worker(customer_id):
            from django.db import close_old_connections

            close_old_connections()
            try:
                customer = Customer.objects.get(pk=customer_id)
                staff_obj = Staff.objects.get(pk=staff.pk)
                service_obj = Service.objects.get(pk=service.pk)
                barrier.wait(timeout=10)
                try:
                    appointment = create_hold(
                        customer, staff_obj, service_obj, START, NOW
                    )
                except BookingError:
                    results.append("error")
                else:
                    results.append(("ok", appointment.pk))
            except Exception as exc:  # pragma: no cover - surfaced below
                unexpected_errors.append(exc)
            finally:
                close_old_connections()

        threads = [
            threading.Thread(target=worker, args=(customer_one.pk,)),
            threading.Thread(target=worker, args=(customer_two.pk,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertFalse(
            any(thread.is_alive() for thread in threads),
            "Worker thread timed out.",
        )
        self.assertEqual(unexpected_errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(
            sum(1 for result in results if isinstance(result, tuple)), 1
        )
        self.assertEqual(results.count("error"), 1)
        self.assertEqual(Appointment.objects.count(), 1)
