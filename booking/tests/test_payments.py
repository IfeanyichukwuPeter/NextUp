import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import PROTECT
from django.db.models.deletion import ProtectedError
from django.test import TestCase, override_settings
from django.utils import timezone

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
    available_slots,
    book_appointment,
    cancel,
    confirm,
    create_hold,
    mark_paid,
    mark_refunded,
)

LAGOS = ZoneInfo("Africa/Lagos")
NOW = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
TODAY = NOW.date()
START = NOW + timedelta(hours=2)  # 11:00 Lagos, inside the booking window


class PaymentModelTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name="Ada", phone="08012345678")
        self.staff = Staff.objects.create(name="Tola")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=15000,
            deposit_kobo=5000,
        )
        self.appointment = create_hold(
            self.customer, self.staff, self.service, START, NOW
        )

    def test_payment_model_fields_defaults_and_protection(self):
        field = Payment._meta.get_field
        self.assertEqual(field("appointment").remote_field.on_delete, PROTECT)
        self.assertTrue(field("reference").unique)
        self.assertTrue(field("paid_at").null)
        self.assertEqual(
            {choice.value for choice in PaymentMethod}, {"ONLINE", "CASH"}
        )
        self.assertEqual(
            {choice.value for choice in PaymentStatus},
            {"PENDING", "PAID", "NEEDS_REFUND", "REFUNDED"},
        )
        self.assertTrue(field("refunded_at").null)

        payment = Payment.objects.create(
            appointment=self.appointment,
            amount_kobo=5000,
        )
        self.assertEqual(payment.method, PaymentMethod.ONLINE)
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertEqual(len(payment.reference), 32)  # token_urlsafe(24)
        self.assertIsNone(payment.paid_at)
        self.assertIsNotNone(payment.created_at)

        other = Payment.objects.create(
            appointment=self.appointment,
            amount_kobo=5000,
        )
        self.assertNotEqual(payment.reference, other.reference)

        with self.assertRaises(ProtectedError), transaction.atomic():
            self.appointment.delete()
        self.assertTrue(Appointment.objects.filter(pk=self.appointment.pk).exists())

    def test_settings_for_hold_length_and_fake_payments(self):
        self.assertEqual(settings.HOLD_MINUTES, 30)
        self.assertIsInstance(settings.FAKE_PAYMENTS_ENABLED, bool)

    @override_settings(HOLD_MINUTES=45)
    def test_create_hold_uses_hold_minutes_setting(self):
        hold = create_hold(
            self.customer,
            self.staff,
            self.service,
            START + timedelta(hours=2),
            NOW,
        )
        self.assertEqual(
            hold.hold_expires_at, NOW + timedelta(minutes=45)
        )


class PaymentServiceTestCase(TestCase):
    def setUp(self):
        self.now = NOW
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

    def book_online(self, name="Ada", phone="08012345678", start=START, now=None):
        return book_appointment(
            name,
            phone,
            self.staff,
            self.service,
            start,
            payment_method=PaymentMethod.ONLINE,
            now=now or self.now,
        )


class BookingPaymentFlowServiceTests(PaymentServiceTestCase):
    def test_zero_deposit_confirms_immediately_without_payment(self):
        free_service = Service.objects.create(
            name="Trim",
            duration_minutes=30,
            price_kobo=3000,
            deposit_kobo=0,
        )
        appointment, payment = book_appointment(
            "Free Guest",
            "08055556666",
            self.staff,
            free_service,
            START,
            payment_method=PaymentMethod.ONLINE,
            now=self.now,
        )
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertIsNone(payment)
        self.assertEqual(Payment.objects.count(), 0)
        self.assertTrue(
            Customer.objects.filter(phone="+2348055556666").exists()
        )

        cash_appointment, cash_payment = book_appointment(
            "Free Cash Guest",
            "08055557777",
            self.staff,
            free_service,
            START + timedelta(hours=2),
            payment_method=PaymentMethod.CASH,
            now=self.now,
        )
        self.assertEqual(cash_appointment.status, AppointmentStatus.CONFIRMED)
        self.assertIsNone(cash_payment)
        self.assertEqual(Payment.objects.count(), 0)

    def test_online_deposit_stays_held_with_pending_payment(self):
        appointment, payment = self.book_online()
        self.assertEqual(appointment.status, AppointmentStatus.HELD)
        self.assertEqual(
            appointment.hold_expires_at, self.now + timedelta(minutes=30)
        )
        self.assertEqual(payment.appointment, appointment)
        self.assertEqual(payment.amount_kobo, 5000)
        self.assertEqual(payment.method, PaymentMethod.ONLINE)
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertEqual(payment.created_at, self.now)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(appointment.payments.count(), 1)

    def test_cash_deposit_confirms_with_paid_cash_payment(self):
        appointment, payment = book_appointment(
            "Cash Guest",
            "08055556666",
            self.staff,
            self.service,
            START,
            payment_method=PaymentMethod.CASH,
            now=self.now,
        )
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(payment.appointment, appointment)
        self.assertEqual(payment.amount_kobo, 5000)
        self.assertEqual(payment.method, PaymentMethod.CASH)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, self.now)

    def test_failed_booking_leaves_no_orphan_customer_or_payment(self):
        self.book_online()
        customers_before = Customer.objects.count()
        with self.assertRaises(BookingError):
            book_appointment(
                "Orphan Risk",
                "08099998888",
                self.staff,
                self.service,
                START + timedelta(minutes=15),
                payment_method=PaymentMethod.ONLINE,
                now=self.now,
            )
        self.assertFalse(
            Customer.objects.filter(phone="+2348099998888").exists()
        )
        self.assertEqual(Customer.objects.count(), customers_before)
        self.assertEqual(Payment.objects.count(), 1)


class MarkPaidTests(PaymentServiceTestCase):
    def test_held_unexpired_payment_confirms(self):
        appointment, payment = self.book_online()
        paid_at = self.now + timedelta(minutes=5)

        result = mark_paid(payment.reference, 5000, paid_at)

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(result.status, PaymentStatus.PAID)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

    def test_calling_mark_paid_twice_changes_nothing_second_time(self):
        appointment, payment = self.book_online()
        first_paid_at = self.now + timedelta(minutes=5)
        mark_paid(payment.reference, 5000, first_paid_at)

        second = mark_paid(
            payment.reference, 5000, first_paid_at + timedelta(minutes=5)
        )

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(second.status, PaymentStatus.PAID)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, first_paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(Payment.objects.count(), 1)

    def test_wrong_amount_raises_and_changes_nothing(self):
        appointment, payment = self.book_online()

        with self.assertRaises(BookingError):
            mark_paid(payment.reference, 4999, self.now + timedelta(minutes=5))

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.HELD)
        self.assertGreater(appointment.hold_expires_at, self.now)

        with self.assertRaises(BookingError):
            mark_paid("missing-reference", 5000, self.now)

    def test_expired_held_payment_with_free_future_slot_confirms(self):
        appointment, payment = self.book_online()
        at_expiry = appointment.hold_expires_at

        mark_paid(payment.reference, 5000, at_expiry)

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, at_expiry)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

    def test_expired_status_confirms_only_through_mark_paid(self):
        appointment, payment = self.book_online()
        expiry = appointment.hold_expires_at
        with self.assertRaises(BookingError):
            confirm(appointment, expiry)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.EXPIRED)

        with self.assertRaises(BookingError):
            confirm(appointment, expiry + timedelta(minutes=1))

        paid_at = expiry + timedelta(minutes=1)
        mark_paid(payment.reference, 5000, paid_at)

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

    def test_expired_payment_with_slot_taken_needs_refund(self):
        appointment, payment = self.book_online()
        expiry = appointment.hold_expires_at
        replacement = create_hold(
            self.other_customer,
            self.staff,
            self.service,
            START,
            expiry,
        )
        self.assertEqual(replacement.status, AppointmentStatus.HELD)

        mark_paid(payment.reference, 5000, expiry + timedelta(minutes=1))

        payment.refresh_from_db()
        appointment.refresh_from_db()
        replacement.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(payment.paid_at)
        self.assertNotEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(replacement.status, AppointmentStatus.HELD)

    def test_two_holds_competing_for_one_slot(self):
        # First case: the old hold tries to pay after a new hold took the slot.
        old_appointment, old_payment = self.book_online(
            name="Old Guest", phone="08011111111"
        )
        expiry = old_appointment.hold_expires_at
        new_appointment, new_payment = book_appointment(
            "New Guest",
            "08022222222",
            self.staff,
            self.service,
            START,
            payment_method=PaymentMethod.ONLINE,
            now=expiry,
        )
        mark_paid(old_payment.reference, 5000, expiry + timedelta(minutes=1))
        old_payment.refresh_from_db()
        old_appointment.refresh_from_db()
        self.assertEqual(old_payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertEqual(old_appointment.status, AppointmentStatus.HELD)

        mark_paid(new_payment.reference, 5000, expiry + timedelta(minutes=2))
        new_payment.refresh_from_db()
        new_appointment.refresh_from_db()
        self.assertEqual(new_payment.status, PaymentStatus.PAID)
        self.assertEqual(new_appointment.status, AppointmentStatus.CONFIRMED)

        # Second case: the current hold pays first; the stale hold is refunded.
        other_staff = Staff.objects.create(name="Kemi")
        first_appointment, first_payment = book_appointment(
            "First Guest",
            "08033333333",
            other_staff,
            self.service,
            START,
            payment_method=PaymentMethod.ONLINE,
            now=self.now,
        )
        first_expiry = first_appointment.hold_expires_at
        second_appointment, second_payment = book_appointment(
            "Second Guest",
            "08044444444",
            other_staff,
            self.service,
            START,
            payment_method=PaymentMethod.ONLINE,
            now=first_expiry,
        )

        mark_paid(second_payment.reference, 5000, first_expiry + timedelta(minutes=1))
        mark_paid(first_payment.reference, 5000, first_expiry + timedelta(minutes=2))
        second_payment.refresh_from_db()
        second_appointment.refresh_from_db()
        first_payment.refresh_from_db()
        first_appointment.refresh_from_db()
        self.assertEqual(second_payment.status, PaymentStatus.PAID)
        self.assertEqual(second_appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(first_payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertNotEqual(first_appointment.status, AppointmentStatus.CONFIRMED)

    def test_time_passed_needs_refund(self):
        # Hold still unexpired, but the appointment start time has passed.
        near_start = self.now + timedelta(minutes=10)
        appointment, payment = self.book_online(start=near_start)
        mark_paid(payment.reference, 5000, self.now + timedelta(minutes=15))
        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.HELD)

        # Hold expired and appointment time in the past.
        other_staff = Staff.objects.create(name="Past Staff")
        past_start = self.now + timedelta(minutes=10)
        past_appointment, past_payment = book_appointment(
            "Past Guest",
            "08055556666",
            other_staff,
            self.service,
            past_start,
            payment_method=PaymentMethod.ONLINE,
            now=self.now,
        )
        expiry = past_appointment.hold_expires_at
        mark_paid(
            past_payment.reference,
            5000,
            max(expiry, past_start) + timedelta(minutes=1),
        )
        past_payment.refresh_from_db()
        past_appointment.refresh_from_db()
        self.assertEqual(past_payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertNotEqual(past_appointment.status, AppointmentStatus.CONFIRMED)

    def test_cancelled_appointment_needs_refund(self):
        appointment, payment = self.book_online()
        cancel(appointment, self.now + timedelta(minutes=5))

        mark_paid(payment.reference, 5000, self.now + timedelta(minutes=6))

        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(payment.paid_at)
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)

        # A refunded payment stays unchanged on a later callback.
        mark_paid(payment.reference, 5000, self.now + timedelta(minutes=7))
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(payment.paid_at)


@override_settings(FAKE_PAYMENTS_ENABLED=True)
class PaymentViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="frontdesk", password="front-desk-pass"
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.staff = Staff.objects.create(name="Tola")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=15000,
            deposit_kobo=5000,
        )
        self.zero_service = Service.objects.create(
            name="Trim",
            duration_minutes=30,
            price_kobo=3000,
            deposit_kobo=0,
        )

    @contextmanager
    def at(self, moment):
        fake_timezone = mock.MagicMock(wraps=timezone)
        fake_timezone.now.return_value = moment
        with mock.patch("booking.views.timezone", fake_timezone):
            yield

    def booking_data(self, **overrides):
        data = {
            "name": "Ada Guest",
            "phone": "08012345678",
            "service": self.service.pk,
            "staff": self.staff.pk,
            "start_at": available_slots(
                self.staff, self.service, TODAY, NOW
            )[2].isoformat(),
        }
        data.update(overrides)
        return data

    def make_online_booking(
        self,
        now=NOW,
        name="Ada Guest",
        phone="08012345678",
        start=START,
        staff=None,
    ):
        return book_appointment(
            name,
            phone,
            staff or self.staff,
            self.service,
            start,
            payment_method=PaymentMethod.ONLINE,
            now=now,
        )

    def hidden_csrf(self, response):
        match = re.search(
            r'name="csrfmiddlewaretoken"[^>]*value="([^"]+)"',
            response.content.decode(),
        )
        self.assertIsNotNone(match)
        return match.group(1)

    def test_zero_deposit_booking_confirms_immediately_without_payment(self):
        chosen = available_slots(self.staff, self.zero_service, TODAY, NOW)[2]
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                self.booking_data(
                    service=self.zero_service.pk,
                    start_at=chosen.isoformat(),
                ),
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-10")
        appointment = Appointment.objects.get()
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(Payment.objects.count(), 0)

    def test_default_booking_holds_and_shows_payment_link_page(self):
        with self.at(NOW):
            response = self.client.post("/book/", self.booking_data())

        self.assertEqual(response.status_code, 302)
        appointment = Appointment.objects.get()
        payment = Payment.objects.get()
        self.assertEqual(appointment.status, AppointmentStatus.HELD)
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertEqual(payment.method, PaymentMethod.ONLINE)
        self.assertEqual(response.url, f"/appointments/{appointment.pk}/payment-link/")

        with self.at(NOW):
            link_response = self.client.get(response.url)
        self.assertEqual(link_response.status_code, 200)
        pay_path = f"/pay/{payment.reference}/"
        self.assertContains(link_response, pay_path)
        self.assertContains(link_response, 'type="text" readonly')
        self.assertContains(link_response, "09:30")
        self.assertContains(link_response, "₦50.00")

        # Public pay page shows service, time, amount and expiry, not personal data.
        self.client.logout()
        with self.at(NOW):
            pay_response = self.client.get(pay_path)
        self.assertEqual(pay_response.status_code, 200)
        self.assertContains(pay_response, "Silk press")
        self.assertContains(pay_response, "11:00")
        self.assertContains(pay_response, "₦50.00")
        self.assertContains(pay_response, "09:30")
        self.assertContains(pay_response, f"/pay/{payment.reference}/fake/")
        self.assertContains(pay_response, "csrfmiddlewaretoken")
        self.assertNotContains(pay_response, "Ada Guest")
        self.assertNotContains(pay_response, "08012345678")
        self.assertNotContains(pay_response, "+2348012345678")
        self.assertNotContains(pay_response, "<script")

        # Paying through the fake provider confirms the appointment.
        with self.at(NOW + timedelta(minutes=5)):
            paid_response = self.client.post(f"/pay/{payment.reference}/fake/")
        self.assertEqual(paid_response.status_code, 302)
        self.assertEqual(
            paid_response.url, f"/pay/{payment.reference}/"
        )
        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, NOW + timedelta(minutes=5))
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

        with self.at(NOW + timedelta(minutes=5)):
            receipt = self.client.get(paid_response.url)
        self.assertEqual(receipt.status_code, 200)
        self.assertContains(receipt, "Payment receipt")
        self.assertContains(receipt, "Paid")
        self.assertNotContains(receipt, f"/pay/{payment.reference}/fake/")
        self.assertNotContains(receipt, "Pay ₦")
        self.assertNotContains(receipt, "Ada Guest")
        self.assertNotContains(receipt, "08012345678")

        self.client.force_login(self.user)
        with self.at(NOW + timedelta(minutes=5)):
            schedule = self.client.get("/?date=2030-01-10")
        self.assertContains(schedule, "Paid online")
        self.assertNotContains(schedule, "Awaiting")

    def test_cash_deposit_booking_confirms_and_schedule_shows_paid_cash(self):
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                self.booking_data(payment_method="cash"),
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-10")

        appointment = Appointment.objects.get()
        payment = Payment.objects.get()
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(payment.method, PaymentMethod.CASH)
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, NOW)

        with self.at(NOW):
            schedule = self.client.get("/?date=2030-01-10")
        self.assertContains(schedule, "Paid cash")

    def test_schedule_shows_awaiting_and_links_held_row_to_payment_link(self):
        appointment, payment = self.make_online_booking()
        with self.at(NOW):
            response = self.client.get("/?date=2030-01-10")
        self.assertContains(response, "Awaiting")
        self.assertContains(
            response, f'href="/appointments/{appointment.pk}/payment-link/"'
        )
        self.assertTrue(payment.reference)

    def test_schedule_warning_lists_needs_refund_payments(self):
        old_appointment, old_payment = self.make_online_booking(
            name="Refund Guest", phone="08011111111"
        )
        expiry = old_appointment.hold_expires_at
        replacement = create_hold(
            Customer.objects.create(name="Replacement", phone="08022222222"),
            self.staff,
            self.service,
            START,
            expiry,
        )
        self.assertTrue(replacement.pk)
        mark_paid(old_payment.reference, 5000, expiry + timedelta(minutes=1))

        with self.at(expiry + timedelta(minutes=2)):
            response = self.client.get("/?date=2030-01-10")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Payments needing a refund", html)
        self.assertIn("Needs refund", html)
        self.assertIn(old_payment.reference, html)
        self.assertIn("Refund Guest", html)
        self.assertIn('data-status="NEEDS_REFUND"', html)
        self.assertLess(
            html.index("Payments needing a refund"),
            html.index("Day schedule"),
        )

    def test_expired_link_says_expired_and_has_no_pay_button(self):
        appointment, payment = self.make_online_booking()
        expires_at = appointment.hold_expires_at
        with self.at(expires_at):
            response = self.client.get(f"/pay/{payment.reference}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "expired")
        self.assertNotContains(response, f"/pay/{payment.reference}/fake/")
        self.assertNotContains(response, "Pay ₦")
        self.assertNotContains(response, "Ada Guest")

    def test_fake_payment_after_expiry_confirms_when_slot_still_free(self):
        appointment, payment = self.make_online_booking()
        expires_at = appointment.hold_expires_at
        pay_time = expires_at + timedelta(minutes=1)

        with self.at(pay_time):
            response = self.client.post(f"/pay/{payment.reference}/fake/")
        self.assertEqual(response.status_code, 302)
        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(payment.paid_at, pay_time)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

    def test_fake_payment_when_slot_taken_flags_needs_refund(self):
        old_appointment, old_payment = self.make_online_booking(
            name="Late Guest", phone="08011111111"
        )
        expiry = old_appointment.hold_expires_at
        create_hold(
            Customer.objects.create(name="Fast Guest", phone="08022222222"),
            self.staff,
            self.service,
            START,
            expiry,
        )

        with self.at(expiry + timedelta(minutes=1)):
            response = self.client.post(f"/pay/{old_payment.reference}/fake/")
        self.assertEqual(response.status_code, 302)
        old_payment.refresh_from_db()
        old_appointment.refresh_from_db()
        self.assertEqual(old_payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(old_payment.paid_at)
        self.assertNotEqual(old_appointment.status, AppointmentStatus.CONFIRMED)

        with self.at(expiry + timedelta(minutes=2)):
            pay_page = self.client.get(response.url)
        self.assertContains(pay_page, "refund")
        self.assertNotContains(pay_page, f"/pay/{old_payment.reference}/fake/")

    @override_settings(FAKE_PAYMENTS_ENABLED=False)
    def test_fake_route_returns_404_when_disabled(self):
        appointment, payment = self.make_online_booking()
        response = self.client.post(f"/pay/{payment.reference}/fake/")
        self.assertEqual(response.status_code, 404)
        payment.refresh_from_db()
        appointment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertEqual(appointment.status, AppointmentStatus.HELD)

        with self.at(NOW):
            pay_page = self.client.get(f"/pay/{payment.reference}/")
        self.assertEqual(pay_page.status_code, 200)
        self.assertNotContains(pay_page, f"/pay/{payment.reference}/fake/")

    def test_unknown_payment_reference_returns_404(self):
        with self.at(NOW):
            self.assertEqual(self.client.get("/pay/nope/").status_code, 404)
            self.assertEqual(
                self.client.post("/pay/nope/fake/").status_code, 404
            )

    def test_payment_link_requires_login_and_unknown_appointment_404(self):
        appointment, _payment = self.make_online_booking()
        link_url = f"/appointments/{appointment.pk}/payment-link/"

        self.client.logout()
        with self.at(NOW):
            anonymous = self.client.get(link_url)
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous.url.startswith("/accounts/login/"))

        self.client.force_login(self.user)
        with self.at(NOW):
            self.assertEqual(
                self.client.get("/appointments/999999/payment-link/").status_code,
                404,
            )
            no_payment = Appointment.objects.create(
                customer=Customer.objects.create(
                    name="No Payment", phone="08077778888"
                ),
                staff=self.staff,
                service=self.zero_service,
                start_at=START,
                end_at=START + timedelta(minutes=30),
                status=AppointmentStatus.CONFIRMED,
                deposit_kobo=0,
            )
            self.assertEqual(
                self.client.get(
                    f"/appointments/{no_payment.pk}/payment-link/"
                ).status_code,
                404,
            )

    def test_pay_page_never_leaks_personal_data_in_any_state(self):
        secret_name = "Very Private Person"
        secret_phone = "08099887766"
        appointment, payment = self.make_online_booking(
            name=secret_name, phone=secret_phone
        )
        expires_at = appointment.hold_expires_at

        with self.at(NOW):
            pending = self.client.get(f"/pay/{payment.reference}/")
        with self.at(expires_at):
            expired = self.client.get(f"/pay/{payment.reference}/")
        mark_paid(payment.reference, 5000, expires_at)
        with self.at(NOW):
            paid = self.client.get(f"/pay/{payment.reference}/")

        for response in (pending, expired, paid):
            self.assertEqual(response.status_code, 200)
            html = response.content.decode()
            self.assertNotIn(secret_name, html)
            self.assertNotIn(secret_phone, html)
            self.assertNotIn("+2348099887766", html)

        other_staff = Staff.objects.create(name="Kemi")
        cancelled_appointment, cancelled_payment = self.make_online_booking(
            name=secret_name,
            phone="08099887767",
            now=NOW,
            start=START + timedelta(hours=2),
            staff=other_staff,
        )
        cancel(cancelled_appointment, NOW + timedelta(minutes=1))
        mark_paid(cancelled_payment.reference, 5000, NOW + timedelta(minutes=2))
        with self.at(NOW + timedelta(minutes=3)):
            refund = self.client.get(f"/pay/{cancelled_payment.reference}/")
        self.assertNotIn(secret_name, refund.content.decode())
        self.assertNotIn("08099887767", refund.content.decode())

    def test_fake_route_csrf_is_enforced(self):
        appointment, payment = self.make_online_booking()
        from django.test import Client

        csrf_client = Client(enforce_csrf_checks=True)
        with self.at(NOW):
            page = csrf_client.get(f"/pay/{payment.reference}/")
        token = self.hidden_csrf(page)

        rejected = csrf_client.post(f"/pay/{payment.reference}/fake/")
        self.assertEqual(rejected.status_code, 403)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PENDING)

        with self.at(NOW):
            accepted = csrf_client.post(
                f"/pay/{payment.reference}/fake/",
                {"csrfmiddlewaretoken": token},
            )
        self.assertEqual(accepted.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
