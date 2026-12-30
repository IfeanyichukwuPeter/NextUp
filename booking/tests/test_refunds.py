from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from booking.admin import PaymentAdmin
from booking.models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Service,
    Staff,
)
from booking.services import (
    BookingError,
    book_appointment,
    cancel,
    create_hold,
    mark_paid,
    mark_refunded,
)

LAGOS = ZoneInfo("Africa/Lagos")
NOW = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
START = NOW + timedelta(hours=2)


class RefundTestCase(TestCase):
    def setUp(self):
        self.now = NOW
        self.customer = Customer.objects.create(name="Ada", phone="08012345678")
        self.other_customer = Customer.objects.create(
            name="Bola", phone="08087654321"
        )
        self.staff = Staff.objects.create(name="Tola")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=15000,
            deposit_kobo=5000,
        )

    def make_booking(self, payment_method=PaymentMethod.ONLINE, now=None):
        return book_appointment(
            "Ada",
            "08012345678",
            self.staff,
            self.service,
            START,
            payment_method=payment_method,
            now=now or self.now,
        )

    def make_needs_refund_payment(self):
        appointment, payment = self.make_booking()
        cancel(appointment, self.now + timedelta(minutes=1))
        mark_paid(
            payment.reference, 5000, self.now + timedelta(minutes=2)
        )
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.NEEDS_REFUND)
        return appointment, payment

    def make_cancelled_paid_payment(self):
        appointment, payment = self.make_booking(
            payment_method=PaymentMethod.CASH
        )
        cancel(appointment, self.now + timedelta(minutes=1))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)
        return appointment, payment


class MarkRefundedServiceTests(RefundTestCase):
    def test_needs_refund_payment_can_be_marked_refunded(self):
        appointment, payment = self.make_needs_refund_payment()
        paid_at = payment.paid_at
        refunded_at = self.now + timedelta(minutes=5)

        result = mark_refunded(payment, refunded_at)

        payment.refresh_from_db()
        self.assertEqual(result.status, PaymentStatus.REFUNDED)
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(payment.refunded_at, refunded_at)
        self.assertEqual(payment.paid_at, paid_at)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)

    def test_paid_payment_on_cancelled_appointment_can_be_refunded(self):
        appointment, payment = self.make_cancelled_paid_payment()
        refunded_at = self.now + timedelta(minutes=5)

        mark_refunded(payment, refunded_at)

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(payment.refunded_at, refunded_at)
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)

    def test_paid_payment_on_non_cancelled_appointment_is_rejected(self):
        appointment, payment = self.make_booking(
            payment_method=PaymentMethod.CASH
        )
        with self.assertRaises(BookingError):
            mark_refunded(payment, self.now + timedelta(minutes=5))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertIsNone(payment.refunded_at)

    def test_pending_payment_is_rejected(self):
        appointment, payment = self.make_booking()
        with self.assertRaises(BookingError):
            mark_refunded(payment, self.now + timedelta(minutes=5))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertIsNone(payment.refunded_at)

    def test_already_refunded_payment_is_rejected(self):
        appointment, payment = self.make_needs_refund_payment()
        first_refunded_at = self.now + timedelta(minutes=5)
        mark_refunded(payment, first_refunded_at)
        with self.assertRaises(BookingError):
            mark_refunded(payment, first_refunded_at + timedelta(minutes=1))
        payment.refresh_from_db()
        self.assertEqual(payment.refunded_at, first_refunded_at)

    def test_mark_paid_on_refunded_payment_changes_nothing(self):
        appointment, payment = self.make_needs_refund_payment()
        refunded_at = self.now + timedelta(minutes=5)
        mark_refunded(payment, refunded_at)

        later = self.now + timedelta(minutes=10)
        mark_paid(payment.reference, 5000, later)

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(payment.refunded_at, refunded_at)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)
        self.assertEqual(Payment.objects.count(), 1)

    def test_mark_paid_on_refunded_payment_still_rejects_wrong_amount(self):
        appointment, payment = self.make_needs_refund_payment()
        mark_refunded(payment, self.now + timedelta(minutes=5))
        with self.assertRaises(BookingError):
            mark_paid(payment.reference, 4999, self.now + timedelta(minutes=6))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)


class RefundScheduleViewTests(RefundTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="frontdesk", password="front-desk-pass"
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    @contextmanager
    def at(self, moment):
        fake_timezone = mock.MagicMock(wraps=timezone)
        fake_timezone.now.return_value = moment
        with mock.patch("booking.views.timezone", fake_timezone):
            yield

    def test_schedule_warning_lists_needs_refund_and_cancelled_paid(self):
        _, needs_refund = self.make_needs_refund_payment()
        _, cancelled_paid = self.make_cancelled_paid_payment()

        with self.at(NOW):
            response = self.client.get("/?date=2030-01-10")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Needs refund", html)
        self.assertIn("Cancelled: decide refund", html)
        self.assertIn(needs_refund.reference, html)
        self.assertIn(cancelled_paid.reference, html)
        self.assertIn(
            f'href="/payments/{needs_refund.pk}/refunded/"', html
        )
        self.assertIn(
            f'href="/payments/{cancelled_paid.pk}/refunded/"', html
        )

    def test_refund_action_get_confirms_and_post_updates_and_redirects(self):
        appointment, payment = self.make_cancelled_paid_payment()
        url = f"/payments/{payment.pk}/refunded/"

        with self.at(NOW):
            get_response = self.client.get(url)
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, "Mark payment as refunded?")
        self.assertContains(get_response, 'method="post"')
        self.assertContains(get_response, "csrfmiddlewaretoken")
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertIsNone(payment.refunded_at)

        with self.at(NOW + timedelta(minutes=5)):
            post_response = self.client.post(url)
        self.assertEqual(post_response.status_code, 302)
        self.assertEqual(post_response.url, "/?date=2030-01-10")
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(payment.refunded_at, NOW + timedelta(minutes=5))

        with self.at(NOW + timedelta(minutes=5)):
            schedule = self.client.get("/?date=2030-01-10")
        self.assertContains(schedule, "Payment marked as refunded.")
        self.assertNotContains(schedule, payment.reference)

    def test_refund_needs_refund_and_invalid_state_errors_are_messages(self):
        _, needs_refund = self.make_needs_refund_payment()
        with self.at(NOW + timedelta(minutes=5)):
            response = self.client.post(
                f"/payments/{needs_refund.pk}/refunded/"
            )
        self.assertEqual(response.status_code, 302)
        needs_refund.refresh_from_db()
        self.assertEqual(needs_refund.status, PaymentStatus.REFUNDED)

        appointment, pending = self.make_booking()
        with self.at(NOW):
            rejected = self.client.post(
                f"/payments/{pending.pk}/refunded/"
            )
        self.assertEqual(rejected.status_code, 200)
        self.assertContains(rejected, "Cannot mark this payment as refunded.")
        pending.refresh_from_db()
        self.assertEqual(pending.status, PaymentStatus.PENDING)
        self.assertIsNone(pending.refunded_at)

    def test_refund_route_requires_login_and_unknown_is_404(self):
        appointment, payment = self.make_needs_refund_payment()
        url = f"/payments/{payment.pk}/refunded/"
        self.client.logout()
        anonymous = self.client.get(url)
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous.url.startswith("/accounts/login/"))

        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get("/payments/999999/refunded/").status_code, 404
        )
        self.assertEqual(
            self.client.post("/payments/999999/refunded/").status_code, 404
        )

    def test_refund_redirect_uses_lagos_local_day(self):
        from django.test import Client
        from zoneinfo import ZoneInfo

        utc = ZoneInfo("UTC")
        start_utc = datetime(2030, 1, 10, 23, 30, tzinfo=utc)
        appointment, payment = book_appointment(
            "Late Guest",
            "08055556666",
            self.staff,
            self.service,
            start_utc,
            payment_method=PaymentMethod.CASH,
            now=datetime(2030, 1, 10, 22, 0, tzinfo=utc),
        )
        cancel(appointment, datetime(2030, 1, 10, 23, 35, tzinfo=utc))
        with self.at(datetime(2030, 1, 11, 0, 45, tzinfo=LAGOS)):
            response = self.client.post(
                f"/payments/{payment.pk}/refunded/"
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-11")


class PaymentAdminTests(RefundTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="secret-pass"
        )

    def test_payment_admin_is_fully_read_only_no_add_no_delete(self):
        appointment, payment = self.make_needs_refund_payment()
        model_admin = admin.site._registry[Payment]
        self.assertIsInstance(model_admin, PaymentAdmin)

        self.assertFalse(model_admin.has_add_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None))
        self.assertFalse(model_admin.has_delete_permission(None, payment))
        readonly = model_admin.get_readonly_fields(None, payment)
        expected = {field.name for field in Payment._meta.fields}
        self.assertEqual(set(readonly), expected)
        self.assertTrue(all(name in readonly for name in expected))

        self.client.force_login(self.superuser)
        from django.urls import reverse

        self.assertEqual(
            self.client.get(reverse("admin:booking_payment_add")).status_code,
            403,
        )
        change_url = reverse(
            "admin:booking_payment_change", args=[payment.pk]
        )
        change_page = self.client.get(change_url)
        self.assertEqual(change_page.status_code, 200)
        self.assertNotContains(change_page, "deletelink")
        self.assertNotContains(change_page, 'name="amount_kobo"')
        self.assertNotContains(change_page, 'name="status"')

        deleted = self.client.post(
            reverse("admin:booking_payment_delete", args=[payment.pk]),
            {"post": "yes"},
        )
        self.assertIn(deleted.status_code, (302, 403))
        self.assertTrue(Payment.objects.filter(pk=payment.pk).exists())
