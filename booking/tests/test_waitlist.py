from contextlib import contextmanager
from datetime import date, datetime, timedelta
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from booking import messaging, waitlist
from booking.models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Service,
    Staff,
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
)
from booking.services import BookingError, cancel, mark_paid

LAGOS = ZoneInfo("Africa/Lagos")
NOW = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
DAY = date(2030, 1, 10)
SLOT = NOW + timedelta(hours=2)  # 11:00, well outside the 30-minute notice.


class WaitlistTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="frontdesk", password="front-desk-pass"
        )

    def setUp(self):
        self.staff = Staff.objects.create(name="Tola")
        self.other_staff = Staff.objects.create(name="Kemi")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=1500000,
            deposit_kobo=500000,
        )
        self.free_service = Service.objects.create(
            name="Quick trim",
            duration_minutes=30,
            price_kobo=300000,
            deposit_kobo=0,
        )
        self.long_service = Service.objects.create(
            name="Long treatment",
            duration_minutes=120,
            price_kobo=2000000,
            deposit_kobo=500000,
        )
        self.counter = 0

    def customer(self, name=None, phone=None):
        self.counter += 1
        return Customer.objects.create(
            name=name or f"Guest {self.counter}",
            phone=phone or f"0801000{self.counter:04d}",
        )

    def make_entry(
        self,
        *,
        customer=None,
        service=None,
        staff=None,
        day=DAY,
        created_at=None,
        status=WaitlistEntryStatus.WAITING,
    ):
        customer = customer or self.customer()
        created_at = created_at or NOW
        return WaitlistEntry.objects.create(
            customer=customer,
            service=service or self.service,
            staff=staff,
            date=day,
            status=status,
            created_at=created_at,
        )

    def make_confirmed_appointment(
        self,
        *,
        staff=None,
        service=None,
        start_at=None,
        customer=None,
    ):
        staff = staff or self.staff
        service = service or self.service
        start_at = start_at or SLOT
        return Appointment.objects.create(
            customer=customer or self.customer(),
            staff=staff,
            service=service,
            start_at=start_at,
            end_at=start_at + timedelta(minutes=service.duration_minutes),
            status=AppointmentStatus.CONFIRMED,
            hold_expires_at=None,
            deposit_kobo=service.deposit_kobo,
            created_at=NOW,
        )

    @contextmanager
    def at(self, moment, target="booking.views.timezone"):
        fake_timezone = mock.MagicMock(wraps=timezone)
        fake_timezone.now.return_value = moment
        with mock.patch(target, fake_timezone):
            yield


class WaitlistModelTests(WaitlistTestCase):
    def test_models_have_expected_statuses_and_unique_offer_constraint(self):
        entry = self.make_entry()
        self.assertEqual(
            {choice.value for choice in WaitlistEntryStatus},
            {"WAITING", "OFFERED", "BOOKED", "REMOVED"},
        )
        self.assertEqual(entry.status, WaitlistEntryStatus.WAITING)
        self.assertEqual(
            {choice.value for choice in WaitlistEntry.Status},
            {"WAITING", "OFFERED", "BOOKED", "REMOVED"},
        )

        appointment = self.make_confirmed_appointment()
        first = WaitlistOffer.objects.create(
            entry=entry,
            appointment=appointment,
            staff=self.staff,
            start_at=SLOT,
            expires_at=NOW + timedelta(minutes=15),
        )
        self.assertGreaterEqual(len(first.token), 20)

        other_appointment = self.make_confirmed_appointment(
            start_at=SLOT + timedelta(hours=1)
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                WaitlistOffer.objects.create(
                    entry=entry,
                    appointment=other_appointment,
                    staff=self.staff,
                    start_at=SLOT,
                    expires_at=NOW + timedelta(minutes=15),
                )


class OfferSlotTests(WaitlistTestCase):
    def test_fifo_order_creates_hold_payment_and_sends_offer(self):
        first_customer = self.customer("First Guest", "08011111111")
        second_customer = self.customer("Second Guest", "08022222222")
        first = self.make_entry(
            customer=first_customer,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            customer=second_customer,
            created_at=NOW - timedelta(hours=1),
        )

        with mock.patch("booking.messaging.send") as send:
            with self.captureOnCommitCallbacks(execute=True):
                offer = waitlist.offer_slot(self.staff, SLOT, NOW)

        self.assertIsNotNone(offer)
        self.assertEqual(offer.entry_id, first.pk)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, WaitlistEntryStatus.OFFERED)
        self.assertEqual(second.status, WaitlistEntryStatus.WAITING)

        appointment = offer.appointment
        self.assertEqual(appointment.status, AppointmentStatus.HELD)
        self.assertEqual(appointment.customer_id, first_customer.pk)
        self.assertEqual(appointment.staff_id, self.staff.pk)
        self.assertEqual(appointment.start_at, SLOT)
        self.assertEqual(appointment.end_at, SLOT + timedelta(minutes=60))
        self.assertEqual(appointment.hold_expires_at, NOW + timedelta(minutes=15))
        self.assertEqual(offer.expires_at, NOW + timedelta(minutes=15))

        payment = Payment.objects.get(appointment=appointment)
        self.assertEqual(payment.status, PaymentStatus.PENDING)
        self.assertEqual(payment.method, PaymentMethod.ONLINE)
        self.assertEqual(payment.amount_kobo, self.service.deposit_kobo)

        send.assert_called_once()
        phone, text = send.call_args.args
        self.assertEqual(phone, first_customer.phone)
        self.assertIn(offer.token, text)
        self.assertIn(f"/offer/{offer.token}/", text)

    def test_free_service_offer_has_no_payment(self):
        entry = self.make_entry(service=self.free_service)
        offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.assertEqual(offer.entry_id, entry.pk)
        self.assertEqual(offer.appointment.deposit_kobo, 0)
        self.assertFalse(Payment.objects.exists())

    def test_staff_and_date_matching_including_anyone(self):
        wrong_staff = self.make_entry(
            staff=self.other_staff, created_at=NOW - timedelta(hours=4)
        )
        wrong_date = self.make_entry(
            staff=None, day=date(2030, 1, 11), created_at=NOW - timedelta(hours=3)
        )
        matching_staff = self.make_entry(
            staff=self.staff, created_at=NOW - timedelta(hours=2)
        )
        anyone = self.make_entry(staff=None, created_at=NOW - timedelta(hours=1))

        offer = waitlist.offer_slot(self.staff, SLOT, NOW)

        self.assertEqual(offer.entry_id, matching_staff.pk)
        wrong_staff.refresh_from_db()
        wrong_date.refresh_from_db()
        anyone.refresh_from_db()
        self.assertEqual(wrong_staff.status, WaitlistEntryStatus.WAITING)
        self.assertEqual(wrong_date.status, WaitlistEntryStatus.WAITING)
        self.assertEqual(anyone.status, WaitlistEntryStatus.WAITING)

    def test_only_anyone_entry_matches_any_staff(self):
        anyone = self.make_entry(staff=None)
        offer = waitlist.offer_slot(self.other_staff, SLOT, NOW)
        self.assertEqual(offer.entry_id, anyone.pk)
        self.assertEqual(offer.staff_id, self.other_staff.pk)
        self.assertEqual(offer.appointment.staff_id, self.other_staff.pk)

    def test_longer_service_that_does_not_fit_before_closing_is_skipped(self):
        late_slot = datetime(2030, 1, 10, 18, 0, tzinfo=LAGOS)
        late_now = datetime(2030, 1, 10, 15, 0, tzinfo=LAGOS)
        long_entry = self.make_entry(
            service=self.long_service, created_at=NOW - timedelta(hours=2)
        )
        short_entry = self.make_entry(
            service=self.free_service, created_at=NOW - timedelta(hours=1)
        )

        offer = waitlist.offer_slot(self.staff, late_slot, late_now)

        # The 120-minute service cannot fit before 19:00; the 30-minute one can.
        self.assertIsNotNone(offer)
        self.assertEqual(offer.entry_id, short_entry.pk)
        long_entry.refresh_from_db()
        self.assertEqual(long_entry.status, WaitlistEntryStatus.WAITING)

        # With only the too-long entry, no offer is created.
        WaitlistOffer.objects.all().delete()
        Appointment.objects.all().delete()
        short_entry.status = WaitlistEntryStatus.REMOVED
        short_entry.save(update_fields=["status"])
        self.assertIsNone(waitlist.offer_slot(self.staff, late_slot, late_now))

    def test_no_offers_for_slots_less_than_thirty_minutes_away(self):
        self.make_entry()
        self.assertIsNone(
            waitlist.offer_slot(
                self.staff, NOW + timedelta(minutes=29), NOW
            )
        )
        self.assertFalse(Appointment.objects.exists())
        self.assertFalse(WaitlistOffer.objects.exists())

    def test_slot_exactly_thirty_minutes_away_can_be_offered(self):
        self.make_entry(service=self.free_service)
        offer = waitlist.offer_slot(
            self.staff, NOW + timedelta(minutes=30), NOW
        )
        self.assertIsNotNone(offer)

    def test_slot_that_is_not_free_gets_no_offer(self):
        self.make_entry()
        self.make_confirmed_appointment(start_at=SLOT)
        self.assertIsNone(waitlist.offer_slot(self.staff, SLOT, NOW))

    def test_cancelling_an_appointment_triggers_offer(self):
        self.make_entry()
        appointment = self.make_confirmed_appointment()
        with mock.patch("booking.messaging.send"):
            cancel(appointment, NOW)
        offer = WaitlistOffer.objects.get()
        self.assertEqual(offer.start_at, SLOT)
        self.assertEqual(offer.staff_id, self.staff.pk)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)


class ClaimDeclineTests(WaitlistTestCase):
    def make_offer(self, *, service=None, staff=None):
        entry = self.make_entry(service=service, staff=staff)
        offer = waitlist.offer_slot(staff or self.staff, SLOT, NOW)
        return entry, offer

    def test_claim_without_deposit_confirms_and_marks_entry_booked(self):
        entry, offer = self.make_offer(service=self.free_service)
        self.client.logout()

        response = self.client.post(f"/offer/{offer.token}/claim/")

        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        appointment = offer.appointment
        appointment.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntryStatus.BOOKED)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertFalse(Payment.objects.exists())

    def test_claim_with_deposit_redirects_to_pay_page_and_payment_books_entry(self):
        entry, offer = self.make_offer(service=self.service)
        payment = Payment.objects.get(appointment=offer.appointment)
        self.client.logout()

        response = self.client.post(f"/offer/{offer.token}/claim/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"/pay/{payment.reference}/")
        entry.refresh_from_db()
        offer.appointment.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntryStatus.OFFERED)
        self.assertEqual(offer.appointment.status, AppointmentStatus.HELD)

        mark_paid(payment.reference, payment.amount_kobo, NOW + timedelta(minutes=2))
        entry.refresh_from_db()
        offer.appointment.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.PAID)
        self.assertEqual(offer.appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(entry.status, WaitlistEntryStatus.BOOKED)

    def test_expired_claim_does_not_confirm_and_offers_next_person(self):
        first_customer = self.customer("Expired Guest", "08033333333")
        first = self.make_entry(
            customer=first_customer,
            service=self.free_service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.assertEqual(offer.entry_id, first.pk)
        self.client.logout()

        expired_at = NOW + timedelta(minutes=16)
        with self.at(expired_at):
            response = self.client.post(f"/offer/{offer.token}/claim/")

        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        old_appointment = Appointment.objects.get(pk=offer.appointment_id)
        self.assertEqual(old_appointment.status, AppointmentStatus.EXPIRED)
        self.assertEqual(first.status, WaitlistEntryStatus.WAITING)
        self.assertEqual(second.status, WaitlistEntryStatus.OFFERED)
        next_offer = WaitlistOffer.objects.exclude(pk=offer.pk).get()
        self.assertEqual(next_offer.entry_id, second.pk)
        self.assertEqual(next_offer.appointment.status, AppointmentStatus.HELD)
        self.assertFalse(
            Appointment.objects.filter(
                customer=first_customer,
                status=AppointmentStatus.CONFIRMED,
            ).exists()
        )

    def test_claim_offer_service_raises_when_expired(self):
        first = self.make_entry(service=self.free_service)
        offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        with self.assertRaises(BookingError):
            waitlist.claim_offer(
                offer, NOW + timedelta(minutes=16)
            )
        first.refresh_from_db()
        self.assertEqual(first.status, WaitlistEntryStatus.WAITING)
        offer.appointment.refresh_from_db()
        self.assertEqual(offer.appointment.status, AppointmentStatus.EXPIRED)

    def test_decline_closes_appointment_and_offers_next_person(self):
        first = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.client.logout()

        response = self.client.post(f"/offer/{offer.token}/decline/")

        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        offer.appointment.refresh_from_db()
        self.assertEqual(offer.appointment.status, AppointmentStatus.CANCELLED)
        self.assertEqual(first.status, WaitlistEntryStatus.WAITING)
        next_offer = WaitlistOffer.objects.exclude(pk=offer.pk).get()
        self.assertEqual(next_offer.entry_id, second.pk)
        second_offer = next_offer
        self.assertEqual(second.status, WaitlistEntryStatus.OFFERED)
        self.assertEqual(second_offer.appointment.status, AppointmentStatus.HELD)

    def test_no_repeat_offers_for_same_entry_and_slot(self):
        first = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        waitlist.expire_offer(offer, NOW + timedelta(minutes=16))
        next_offer = WaitlistOffer.objects.exclude(pk=offer.pk).get()
        self.assertEqual(next_offer.entry_id, second.pk)

        waitlist.expire_offer(next_offer, NOW + timedelta(minutes=32))

        # Neither person is offered this same slot again.
        self.assertEqual(WaitlistOffer.objects.count(), 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, WaitlistEntryStatus.WAITING)
        self.assertEqual(second.status, WaitlistEntryStatus.WAITING)


class ProcessWaitlistTests(WaitlistTestCase):
    def test_command_expires_offers_and_unpaid_holds_and_is_idempotent(self):
        first = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)

        stale_hold = Appointment.objects.create(
            customer=self.customer("Stale Hold", "08044444444"),
            staff=self.other_staff,
            service=self.service,
            start_at=SLOT,
            end_at=SLOT + timedelta(minutes=60),
            status=AppointmentStatus.HELD,
            hold_expires_at=NOW + timedelta(minutes=5),
            deposit_kobo=self.service.deposit_kobo,
            created_at=NOW,
        )

        later = NOW + timedelta(minutes=16)
        with mock.patch("booking.messaging.send") as send:
            with self.captureOnCommitCallbacks(execute=True):
                with self.at(later, target="booking.waitlist.timezone"):
                    call_command("process_waitlist")
            offer.appointment.refresh_from_db()
            stale_hold.refresh_from_db()
            first.refresh_from_db()
            second.refresh_from_db()
            self.assertEqual(
                offer.appointment.status, AppointmentStatus.EXPIRED
            )
            self.assertEqual(stale_hold.status, AppointmentStatus.EXPIRED)
            self.assertEqual(first.status, WaitlistEntryStatus.WAITING)
            self.assertEqual(second.status, WaitlistEntryStatus.OFFERED)
            next_offer = WaitlistOffer.objects.exclude(pk=offer.pk).get()
            self.assertEqual(next_offer.entry_id, second.pk)
            offer_count = WaitlistOffer.objects.count()
            self.assertEqual(send.call_count, 1)

            # Running it again must not create or send a second offer.
            with self.at(later, target="booking.waitlist.timezone"):
                call_command("process_waitlist")

        self.assertEqual(WaitlistOffer.objects.count(), offer_count)
        self.assertEqual(send.call_count, 1)

    def test_command_closes_expired_waittlist_offer_appointment(self):
        entry = self.make_entry(service=self.free_service)
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        later = NOW + timedelta(minutes=16)
        with mock.patch("booking.messaging.send"):
            with self.at(later, target="booking.waitlist.timezone"):
                call_command("process_waitlist")
        offer.appointment.refresh_from_db()
        entry.refresh_from_db()
        self.assertEqual(offer.appointment.status, AppointmentStatus.EXPIRED)
        self.assertEqual(entry.status, WaitlistEntryStatus.WAITING)

    def test_send_failure_is_logged_and_never_undoes_cancellation(self):
        self.make_entry()
        appointment = self.make_confirmed_appointment()
        with mock.patch(
            "booking.messaging.send", side_effect=RuntimeError("SMS down")
        ):
            with self.assertLogs("booking.waitlist", level="ERROR") as logs:
                with self.captureOnCommitCallbacks(execute=True):
                    cancel(appointment, NOW)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.CANCELLED)
        self.assertTrue(WaitlistOffer.objects.exists())
        self.assertIn("SMS down", "\n".join(logs.output))

    def test_late_payment_after_slot_went_to_someone_else_needs_refund(self):
        first_customer = self.customer("Late Payer", "08055555555")
        first = self.make_entry(
            customer=first_customer,
            service=self.service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        with mock.patch("booking.messaging.send"):
            first_offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        first_payment = Payment.objects.get(appointment=first_offer.appointment)

        later = NOW + timedelta(minutes=16)
        with mock.patch("booking.messaging.send"):
            waitlist.process_expired(later)
        second_offer = (
            WaitlistOffer.objects.exclude(pk=first_offer.pk).get()
        )
        self.assertEqual(second_offer.entry_id, second.pk)

        self.client.logout()
        with self.at(later):
            claim_response = self.client.post(
                f"/offer/{second_offer.token}/claim/"
            )
        self.assertEqual(claim_response.status_code, 302)
        second_offer.appointment.refresh_from_db()
        self.assertEqual(
            second_offer.appointment.status, AppointmentStatus.CONFIRMED
        )

        mark_paid(
            first_payment.reference,
            first_payment.amount_kobo,
            later + timedelta(minutes=1),
        )
        first_payment.refresh_from_db()
        first_offer.appointment.refresh_from_db()
        self.assertEqual(first_payment.status, PaymentStatus.NEEDS_REFUND)
        self.assertIsNone(first_payment.paid_at)
        self.assertEqual(
            first_offer.appointment.status, AppointmentStatus.EXPIRED
        )
        first.refresh_from_db()
        self.assertEqual(first.status, WaitlistEntryStatus.WAITING)


class WaitlistViewTests(WaitlistTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_waitlist_routes_require_login(self):
        entry = self.make_entry()
        self.client.logout()
        self.assertEqual(self.client.get("/waitlist/").status_code, 302)
        self.assertEqual(
            self.client.post("/waitlist/add/", {}).status_code, 302
        )
        self.assertEqual(
            self.client.post(f"/waitlist/{entry.pk}/remove/", {}).status_code,
            302,
        )
        self.assertFalse(WaitlistEntry.objects.filter(pk=entry.pk, status="REMOVED").exists())

    def test_waitlist_add_valid_and_invalid_does_not_orphan_customer(self):
        before_customers = Customer.objects.count()
        bad = self.client.post(
            "/waitlist/add/",
            {
                "name": "No Service",
                "phone": "08066666666",
                "service": "",
                "staff": "",
                "date": "2030-01-10",
            },
        )
        self.assertEqual(bad.status_code, 302)
        self.assertEqual(Customer.objects.count(), before_customers)
        self.assertFalse(WaitlistEntry.objects.exists())

        good = self.client.post(
            "/waitlist/add/",
            {
                "name": "Ada Wait",
                "phone": "08066666666",
                "service": self.free_service.pk,
                "staff": "",
                "date": "2030-01-10",
            },
        )
        self.assertEqual(good.status_code, 302)
        entry = WaitlistEntry.objects.get()
        self.assertEqual(entry.customer.phone, "+2348066666666")
        self.assertEqual(entry.status, WaitlistEntryStatus.WAITING)
        self.assertIsNone(entry.staff)

    def test_waitlist_page_shows_status_and_active_offer_link(self):
        offered_entry = self.make_entry(
            service=self.free_service, created_at=NOW - timedelta(hours=2)
        )
        self.make_entry(
            service=self.free_service, created_at=NOW - timedelta(hours=1)
        )
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.assertEqual(offer.entry_id, offered_entry.pk)
        with self.at(NOW):
            response = self.client.get("/waitlist/")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Waiting", html)
        self.assertIn("Offered", html)
        self.assertIn("OFFERED", html)
        self.assertIn(f"/offer/{offer.token}/", html)
        self.assertIn('readonly', html)
        self.assertIn("Active offer link", html)

    def test_remove_marks_entry_removed_and_answers_offered_slot(self):
        first = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=2),
        )
        second = self.make_entry(
            service=self.free_service,
            created_at=NOW - timedelta(hours=1),
        )
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        with self.at(NOW):
            response = self.client.post(f"/waitlist/{first.pk}/remove/")
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, WaitlistEntryStatus.REMOVED)
        offer.appointment.refresh_from_db()
        self.assertEqual(offer.appointment.status, AppointmentStatus.CANCELLED)
        self.assertEqual(second.status, WaitlistEntryStatus.OFFERED)

    def test_public_offer_page_leaks_no_personal_data_and_hides_actions_when_expired(self):
        customer = self.customer("Secret Waitlister", "08077777777")
        entry = self.make_entry(
            customer=customer,
            service=self.free_service,
        )
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.client.logout()

        with self.at(NOW):
            active = self.client.get(f"/offer/{offer.token}/")
        self.assertEqual(active.status_code, 200)
        html = active.content.decode()
        self.assertIn("Quick trim", html)
        self.assertNotIn("Tola", html)
        self.assertNotIn("Secret Waitlister", html)
        self.assertNotIn("08077777777", html)
        self.assertNotIn("+2348077777777", html)
        self.assertIn("Claim slot", html)
        self.assertIn("Decline", html)
        self.assertIn("csrfmiddlewaretoken", html)

        later = NOW + timedelta(minutes=16)
        with self.at(later):
            expired = self.client.get(f"/offer/{offer.token}/")
        self.assertEqual(expired.status_code, 200)
        expired_html = expired.content.decode()
        self.assertIn("Offer expired", expired_html)
        self.assertNotIn("Claim slot", expired_html)
        self.assertNotIn("Decline", expired_html)
        self.assertNotIn("Secret Waitlister", expired_html)
        self.assertNotIn("08077777777", expired_html)

    def test_offer_get_routes_are_post_only_and_unknown_token_is_404(self):
        entry = self.make_entry(service=self.free_service)
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        self.client.logout()
        self.assertEqual(
            self.client.get(f"/offer/{offer.token}/claim/").status_code, 405
        )
        self.assertEqual(
            self.client.get(f"/offer/{offer.token}/decline/").status_code, 405
        )
        self.assertEqual(self.client.get("/offer/not-a-real-token/").status_code, 404)

    def test_offer_claim_and_decline_require_csrf_when_enforced(self):
        from django.test import Client

        first = self.make_entry(service=self.free_service)
        with mock.patch("booking.messaging.send"):
            offer = waitlist.offer_slot(self.staff, SLOT, NOW)
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(
            client.post(f"/offer/{offer.token}/claim/").status_code, 403
        )
        offer.appointment.refresh_from_db()
        self.assertEqual(offer.appointment.status, AppointmentStatus.HELD)
        entry = first
        entry.refresh_from_db()
        self.assertEqual(entry.status, WaitlistEntryStatus.OFFERED)


class MessagingTests(TestCase):
    def test_console_sender_prints_phone_and_text(self):
        output = StringIO()
        with mock.patch("sys.stdout", output):
            messaging.send("+2348012345678", "Hello there")
        self.assertIn("+2348012345678", output.getvalue())
        self.assertIn("Hello there", output.getvalue())
