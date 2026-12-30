import re
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from booking.models import Appointment, AppointmentStatus, Customer, Service, Staff
from booking.services import (
    BookingError,
    available_slots,
    book_confirmed,
    cancel,
    complete,
    confirm,
    create_hold,
    mark_no_show,
    normalize_phone,
)

LAGOS = ZoneInfo("Africa/Lagos")
UTC = ZoneInfo("UTC")
NOW = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
TODAY = NOW.date()


class FrontDeskTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="frontdesk", password="front-desk-pass"
        )

    def setUp(self):
        self.client.force_login(self.user)
        self.staff = Staff.objects.create(name="Tola")
        self.other_staff = Staff.objects.create(name="Kemi")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=15000,
            deposit_kobo=5000,
        )
        self.customer = Customer.objects.create(name="Ada", phone="08012345678")

    @contextmanager
    def at(self, moment):
        # Patch only the views module's timezone proxy so session expiry checks
        # (which use django.utils.timezone.now) keep working with a 2030 clock.
        fake_timezone = mock.MagicMock(wraps=timezone)
        fake_timezone.now.return_value = moment
        with mock.patch("booking.views.timezone", fake_timezone):
            yield

    def make_customer(self, name, phone):
        return Customer.objects.create(name=name, phone=phone)

    def make_appointment(
        self,
        *,
        status=AppointmentStatus.CONFIRMED,
        start_at=None,
        end_at=None,
        duration_minutes=None,
        staff=None,
        service=None,
        customer=None,
        hold_expires_at=None,
        name=None,
        phone=None,
    ):
        if customer is None:
            customer = self.customer
            if name or phone:
                customer = self.make_customer(
                    name or f"Customer {Customer.objects.count() + 1}",
                    phone or f"0809{Customer.objects.count():07d}",
                )
        staff = staff or self.staff
        service = service or self.service
        start_at = start_at or (NOW + timedelta(hours=2))
        if end_at is None:
            end_at = start_at + timedelta(
                minutes=duration_minutes or service.duration_minutes
            )
        if status == AppointmentStatus.HELD and hold_expires_at is None:
            hold_expires_at = NOW + timedelta(minutes=5)
        return Appointment.objects.create(
            customer=customer,
            staff=staff,
            service=service,
            start_at=start_at,
            end_at=end_at,
            status=status,
            hold_expires_at=hold_expires_at,
            deposit_kobo=service.deposit_kobo,
            created_at=NOW,
        )

    def hidden_csrf(self, response):
        match = re.search(
            r'name="csrfmiddlewaretoken"[^>]*value="([^"]+)"', response.content.decode()
        )
        self.assertIsNotNone(match, "Expected a CSRF token in the rendered form.")
        return match.group(1)


class AuthenticationViewTests(FrontDeskTestCase):
    def test_login_page_is_public_and_has_csrf_and_stylesheet(self):
        self.client.logout()
        with self.at(NOW):
            response = self.client.get("/accounts/login/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="username"')
        self.assertContains(response, 'name="password"')
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertContains(response, "/static/booking/app.css")
        self.assertNotContains(response, "<script")

    def test_every_route_except_login_requires_login(self):
        appointment = self.make_appointment(status=AppointmentStatus.CONFIRMED)
        self.client.logout()
        get_urls = [
            "/",
            "/book/",
            f"/appointments/{appointment.pk}/cancel/",
            f"/appointments/{appointment.pk}/complete/",
            f"/appointments/{appointment.pk}/no-show/",
            "/accounts/logout/",
        ]
        for url in get_urls:
            with self.subTest(method="GET", url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, f"/accounts/login/?next={url}")

        post_urls = [
            "/book/",
            f"/appointments/{appointment.pk}/cancel/",
            f"/appointments/{appointment.pk}/complete/",
            f"/appointments/{appointment.pk}/no-show/",
            "/accounts/logout/",
        ]
        for url in post_urls:
            with self.subTest(method="POST", url=url):
                response = self.client.post(url, {})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, f"/accounts/login/?next={url}")

        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(Appointment.objects.count(), 1)
        self.assertEqual(Customer.objects.count(), 1)

    def test_login_post_and_bad_credentials(self):
        self.client.logout()
        bad = self.client.post(
            "/accounts/login/", {"username": "frontdesk", "password": "wrong"}
        )
        self.assertEqual(bad.status_code, 200)
        self.assertContains(bad, "Please enter a correct username and password")

        good = self.client.post(
            "/accounts/login/",
            {"username": "frontdesk", "password": "front-desk-pass"},
        )
        self.assertEqual(good.status_code, 302)
        self.assertEqual(good.url, "/")
        self.assertIn("_auth_user_id", self.client.session)

    def test_login_redirects_to_next_parameter(self):
        self.client.logout()
        response = self.client.post(
            "/accounts/login/?next=/book/",
            {
                "username": "frontdesk",
                "password": "front-desk-pass",
                "next": "/book/",
            },
        )
        self.assertRedirects(response, "/book/", fetch_redirect_response=False)

    def test_logout_is_post_only_and_clears_session(self):
        with self.at(NOW):
            schedule = self.client.get("/")
        self.assertEqual(schedule.status_code, 200)
        self.assertContains(schedule, "csrfmiddlewaretoken")

        get_logout = self.client.get("/accounts/logout/")
        self.assertEqual(get_logout.status_code, 405)
        self.assertIn("_auth_user_id", self.client.session)

        post_logout = self.client.post("/accounts/logout/")
        self.assertEqual(post_logout.status_code, 302)
        self.assertEqual(post_logout.url, "/accounts/login/")
        self.assertNotIn("_auth_user_id", self.client.session)

        after = self.client.get("/")
        self.assertEqual(after.status_code, 302)
        self.assertTrue(after.url.startswith("/accounts/login/"))


class ScheduleViewTests(FrontDeskTestCase):
    def test_schedule_filters_hides_and_sorts_daily_appointments(self):
        no_show = self.make_appointment(
            status=AppointmentStatus.NO_SHOW,
            start_at=NOW - timedelta(hours=3),
            name="Yemi NoShow",
            phone="08090000001",
            staff=self.other_staff,
        )
        completed = self.make_appointment(
            status=AppointmentStatus.COMPLETED,
            start_at=NOW - timedelta(hours=2),
            name="Zara Completed",
            phone="08090000002",
        )
        confirmed_past = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW - timedelta(hours=1),
            name="Xavier Past",
            phone="08090000003",
        )
        confirmed_future = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
            name="Wale Future",
            phone="08090000004",
            staff=self.other_staff,
        )
        held = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW + timedelta(hours=3),
            hold_expires_at=NOW + timedelta(minutes=5),
            name="Vera Held",
            phone="08090000005",
        )
        self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW + timedelta(hours=4),
            hold_expires_at=NOW,  # expires exactly now, so it must be hidden
            name="Hidden Expired Hold",
            phone="08090000006",
        )
        self.make_appointment(
            status=AppointmentStatus.CANCELLED,
            start_at=NOW + timedelta(hours=5),
            name="Hidden Cancelled",
            phone="08090000007",
        )
        self.make_appointment(
            status=AppointmentStatus.EXPIRED,
            start_at=NOW + timedelta(hours=6),
            name="Hidden Expired",
            phone="08090000008",
        )
        self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW + timedelta(hours=7),
            hold_expires_at=NOW + timedelta(minutes=10),
            name="Visible Later Hold",
            phone="08090000009",
        )
        self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(days=1),
            name="Tomorrow Guest",
            phone="08090000010",
        )
        self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW - timedelta(days=1),
            name="Yesterday Guest",
            phone="08090000011",
        )

        with self.at(NOW):
            response = self.client.get("/?date=2030-01-10")

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()

        for visible in (
            "Yemi NoShow",
            "Zara Completed",
            "Xavier Past",
            "Wale Future",
            "Vera Held",
            "Visible Later Hold",
        ):
            self.assertIn(visible, html)

        for hidden in (
            "Hidden Expired Hold",
            "Hidden Cancelled",
            "Hidden Expired",
            "Tomorrow Guest",
            "Yesterday Guest",
        ):
            self.assertNotIn(hidden, html)

        # Sorted by start_at: 06:00, 07:00, 08:00, 11:00, 12:00, 16:00.
        ordered_names = [
            "Yemi NoShow",
            "Zara Completed",
            "Xavier Past",
            "Wale Future",
            "Vera Held",
            "Visible Later Hold",
        ]
        positions = [html.index(name) for name in ordered_names]
        self.assertEqual(positions, sorted(positions))

        self.assertContains(response, "Silk press")
        self.assertContains(response, "Tola")
        self.assertContains(response, "Kemi")
        self.assertContains(response, "No-show")
        self.assertContains(response, "Completed")
        self.assertContains(response, "Confirmed")
        self.assertContains(response, "Held")
        self.assertContains(response, 'href="tel:+2348090000001"')
        self.assertContains(response, "06:00")
        self.assertContains(response, "08:00")
        self.assertContains(response, "11:00")
        self.assertContains(response, "12:00")

        self.assertContains(response, 'href="/?date=2030-01-09"')
        self.assertContains(response, 'href="/?date=2030-01-10"')
        self.assertContains(response, 'href="/?date=2030-01-11"')
        self.assertContains(response, "/static/booking/app.css")
        self.assertNotContains(response, "<script")

    def test_invalid_or_missing_date_uses_today(self):
        todays = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
            name="Today Guest",
        )
        other_day = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(days=1),
            name="Other Day Guest",
        )

        for query in ("", "?date=", "?date=not-a-date", "?date=2030-02-30", "?date=2030-1-5"):
            with self.subTest(query=query):
                with self.at(NOW):
                    response = self.client.get(f"/{query}")
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Today Guest")
                self.assertNotContains(response, "Other Day Guest")
                self.assertContains(response, 'datetime="2030-01-10"')
                self.assertEqual(response.context["selected_date"], TODAY)

        self.assertTrue(Appointment.objects.filter(pk=todays.pk).exists())
        self.assertTrue(Appointment.objects.filter(pk=other_day.pk).exists())

    def test_date_filtering_uses_africa_lagos_days(self):
        # 22:30 UTC on Jan 10 is 23:30 in Lagos on Jan 10.
        late_tenth = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 10, 22, 30, tzinfo=UTC),
            name="Late Tenth",
        )
        # 23:30 UTC on Jan 10 is 00:30 in Lagos on Jan 11.
        early_eleventh = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 10, 23, 30, tzinfo=UTC),
            name="Early Eleventh",
        )
        # 22:59 UTC on Jan 11 is 23:59 in Lagos on Jan 11.
        late_eleventh = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 11, 22, 59, tzinfo=UTC),
            name="Late Eleventh",
        )
        # 23:00 UTC on Jan 11 is 00:00 in Lagos on Jan 12.
        start_twelfth = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 11, 23, 0, tzinfo=UTC),
            name="Twelfth Start",
        )

        # The UTC calendar date is still Jan 10, but Lagos is already on Jan 11.
        now_utc_jan_10 = datetime(2030, 1, 10, 23, 30, tzinfo=UTC)
        with self.at(now_utc_jan_10):
            default_response = self.client.get("/")
            jan10 = self.client.get("/?date=2030-01-10")
            jan11 = self.client.get("/?date=2030-01-11")
            jan12 = self.client.get("/?date=2030-01-12")

        self.assertEqual(default_response.context["selected_date"], date(2030, 1, 11))
        self.assertContains(default_response, "Early Eleventh")
        self.assertContains(default_response, "Late Eleventh")
        self.assertNotContains(default_response, "Late Tenth")
        self.assertNotContains(default_response, "Twelfth Start")

        self.assertContains(jan10, "Late Tenth")
        self.assertNotContains(jan10, "Early Eleventh")
        self.assertNotContains(jan10, "Late Eleventh")

        self.assertContains(jan11, "Early Eleventh")
        self.assertContains(jan11, "Late Eleventh")
        self.assertNotContains(jan11, "Late Tenth")
        self.assertNotContains(jan11, "Twelfth Start")

        self.assertContains(jan12, "Twelfth Start")
        self.assertNotContains(jan12, "Late Eleventh")

        self.assertTrue(Appointment.objects.filter(pk=late_tenth.pk).exists())
        self.assertTrue(Appointment.objects.filter(pk=early_eleventh.pk).exists())
        self.assertTrue(Appointment.objects.filter(pk=late_eleventh.pk).exists())
        self.assertTrue(Appointment.objects.filter(pk=start_twelfth.pk).exists())

    def test_action_button_visibility_rules(self):
        future_confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
        )
        past_confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW - timedelta(hours=1),
            staff=self.other_staff,
        )
        boundary_confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW,
            staff=Staff.objects.create(name="Boundary Staff"),
        )
        held_future = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW + timedelta(hours=3),
            hold_expires_at=NOW + timedelta(minutes=5),
        )
        held_past = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW - timedelta(minutes=30),
            hold_expires_at=NOW + timedelta(minutes=5),
            staff=Staff.objects.create(name="Held Past Staff"),
        )
        completed = self.make_appointment(
            status=AppointmentStatus.COMPLETED,
            start_at=NOW - timedelta(hours=2),
            staff=Staff.objects.create(name="Completed Staff"),
        )
        no_show = self.make_appointment(
            status=AppointmentStatus.NO_SHOW,
            start_at=NOW - timedelta(hours=3),
            staff=Staff.objects.create(name="NoShow Staff"),
        )

        with self.at(NOW):
            response = self.client.get("/?date=2030-01-10")
        html = response.content.decode()

        def has(pk, action):
            return f'href="/appointments/{pk}/{action}/"' in html

        self.assertTrue(has(future_confirmed.pk, "cancel"))
        self.assertFalse(has(future_confirmed.pk, "complete"))
        self.assertFalse(has(future_confirmed.pk, "no-show"))

        for appointment in (past_confirmed, boundary_confirmed):
            with self.subTest(pk=appointment.pk):
                self.assertTrue(has(appointment.pk, "cancel"))
                self.assertTrue(has(appointment.pk, "complete"))
                self.assertTrue(has(appointment.pk, "no-show"))

        for appointment in (held_future, held_past):
            with self.subTest(pk=appointment.pk):
                self.assertTrue(has(appointment.pk, "cancel"))
                self.assertFalse(has(appointment.pk, "complete"))
                self.assertFalse(has(appointment.pk, "no-show"))

        for appointment in (completed, no_show):
            with self.subTest(pk=appointment.pk):
                self.assertFalse(has(appointment.pk, "cancel"))
                self.assertFalse(has(appointment.pk, "complete"))
                self.assertFalse(has(appointment.pk, "no-show"))


class BookViewTests(FrontDeskTestCase):
    def get_slots(self, now=NOW, day=TODAY):
        return available_slots(self.staff, self.service, day, now)

    def test_get_book_shows_active_options_only(self):
        inactive_service = Service.objects.create(
            name="Retired Service",
            duration_minutes=30,
            price_kobo=5000,
            deposit_kobo=0,
            active=False,
        )
        inactive_staff = Staff.objects.create(name="Retired Staff", active=False)
        with self.at(NOW):
            response = self.client.get("/book/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Silk press")
        self.assertContains(response, "Tola")
        self.assertNotContains(response, "Retired Service")
        self.assertNotContains(response, "Retired Staff")
        self.assertContains(response, "/static/booking/app.css")
        self.assertNotContains(response, "<script")
        self.assertTrue(inactive_service.pk)
        self.assertTrue(inactive_staff.pk)

    def test_get_book_with_selection_lists_free_slots(self):
        blocked_start = datetime(2030, 1, 10, 11, 0, tzinfo=LAGOS)
        self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=blocked_start,
            end_at=blocked_start + timedelta(hours=1),
        )
        with self.at(NOW):
            response = self.client.get(
                f"/book/?service={self.service.pk}&staff={self.staff.pk}&date=2030-01-10"
            )

        self.assertEqual(response.status_code, 200)
        slots = response.context["slots"]
        local_times = [timezone.localtime(slot).strftime("%H:%M") for slot in slots]
        self.assertEqual(len(slots), 16)  # 19 grid slots minus 3 overlapping 11:00-12:00
        self.assertIn("10:00", local_times)
        self.assertNotIn("10:30", local_times)
        self.assertNotIn("11:00", local_times)
        self.assertNotIn("11:30", local_times)
        self.assertIn("12:00", local_times)

        html = response.content.decode()
        values = re.findall(r'name="start_at"[^>]*value="([^"]+)"', html)
        self.assertEqual(len(values), 16)
        self.assertIn(slots[0].isoformat(), {parse_datetime(v).isoformat() for v in values})
        self.assertContains(response, 'name="name"')
        self.assertContains(response, 'name="phone"')
        self.assertNotContains(response, "<script")

    def test_book_get_invalid_date_uses_lagos_today_and_invalid_selection_is_handled(self):
        now = datetime(2030, 1, 10, 23, 30, tzinfo=UTC)  # Lagos Jan 11 00:30
        with self.at(now):
            response = self.client.get(
                f"/book/?service={self.service.pk}&staff={self.staff.pk}&date=bad"
            )
            bad_selection = self.client.get("/book/?service=not-an-id&staff=")
            inactive_staff = Staff.objects.create(name="Inactive", active=False)
            inactive_response = self.client.get(
                f"/book/?service={self.service.pk}&staff={inactive_staff.pk}&date=2030-01-11"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_date"], date(2030, 1, 11))
        self.assertContains(response, "09:00")
        self.assertContains(response, "18:00")

        self.assertEqual(bad_selection.status_code, 200)
        self.assertContains(bad_selection, "Please choose an active service and staff member.")

        self.assertEqual(inactive_response.status_code, 200)
        self.assertEqual(inactive_response.context["slots"], [])
        self.assertContains(
            inactive_response, "Please choose an active service and staff member."
        )

    def test_successful_booking_creates_customer_and_confirmed_appointment(self):
        chosen = self.get_slots()[2]  # 10:00 Lagos, with NOW at 09:00
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                {
                    "name": "New Guest",
                    "phone": "08055556666",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                    "payment_method": "CASH",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-10")

        customer = Customer.objects.get(phone="+2348055556666")
        self.assertEqual(customer.name, "New Guest")
        appointment = Appointment.objects.get()
        self.assertEqual(appointment.customer, customer)
        self.assertEqual(appointment.staff, self.staff)
        self.assertEqual(appointment.service, self.service)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(appointment.start_at, chosen)
        self.assertEqual(appointment.end_at, chosen + timedelta(minutes=60))
        self.assertEqual(appointment.deposit_kobo, self.service.deposit_kobo)

        with self.at(NOW):
            schedule = self.client.get("/?date=2030-01-10")
        self.assertContains(schedule, "New Guest")
        self.assertContains(schedule, "Confirmed")
        self.assertContains(schedule, "Appointment booked for New Guest at 10:00.")

    def test_existing_customer_name_is_preserved_when_booking(self):
        chosen = self.get_slots()[2]
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                {
                    "name": "Completely New Name",
                    "phone": "08012345678",  # already belongs to Ada
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Customer.objects.filter(phone="+2348012345678").count(), 1)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.name, "Ada")
        appointment = Appointment.objects.get()
        self.assertEqual(appointment.customer_id, self.customer.pk)

    def test_double_booking_shows_taken_message_keeps_details_and_lists_fresh_slots(self):
        chosen = self.get_slots()[2]
        with self.at(NOW):
            first = self.client.post(
                "/book/",
                {
                    "name": "First Guest",
                    "phone": "08011111111",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )
            self.assertEqual(first.status_code, 302)
            fresh_slots = self.get_slots()
            self.assertNotIn(chosen, fresh_slots)

            second = self.client.post(
                "/book/",
                {
                    "name": "Second Guest",
                    "phone": "08022222222",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )

        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "That slot was just taken")
        self.assertContains(second, 'value="Second Guest"')
        self.assertContains(second, 'value="08022222222"')
        self.assertContains(second, f">{fresh_slots[0]:%H:%M}<")
        self.assertContains(second, f">{fresh_slots[1]:%H:%M}<")
        values = re.findall(
            r'name="start_at"[^>]*value="([^"]+)"', second.content.decode()
        )
        parsed_values = [parse_datetime(value) for value in values]
        self.assertNotIn(chosen, parsed_values)
        self.assertEqual(parsed_values, fresh_slots)

        self.assertEqual(Appointment.objects.count(), 1)
        self.assertFalse(Customer.objects.filter(phone="+2348022222222").exists())

    def test_slot_taken_race_maps_service_error_to_taken_message(self):
        chosen = self.get_slots()[2]
        with self.at(NOW), mock.patch(
            "booking.views.available_slots", return_value=[chosen]
        ), mock.patch(
            "booking.views.book_appointment",
            side_effect=BookingError("Slot is not available."),
        ):
            response = self.client.post(
                "/book/",
                {
                    "name": "Race Guest",
                    "phone": "08033334444",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "That slot was just taken")
        self.assertContains(response, 'value="Race Guest"')
        self.assertContains(response, 'value="08033334444"')
        self.assertFalse(Customer.objects.filter(phone="+2348033334444").exists())
        self.assertEqual(Appointment.objects.count(), 0)

    def test_off_grid_and_invalid_start_times_are_rejected(self):
        chosen = self.get_slots()[2]  # 10:00
        off_grid = chosen + timedelta(minutes=15)
        outside_hours = datetime(2030, 1, 10, 20, 0, tzinfo=LAGOS)
        cases = [
            (off_grid.isoformat(), "Please choose one of the available time slots."),
            (outside_hours.isoformat(), "Please choose one of the available time slots."),
            ("2030-01-10T10:00:00", "Start time must include a timezone offset."),
            ("not-a-datetime", "Enter a valid start time."),
        ]

        with self.at(NOW):
            for index, (raw_start, expected_message) in enumerate(cases):
                with self.subTest(raw_start=raw_start):
                    phone = f"0807777000{index}"
                    response = self.client.post(
                        "/book/",
                        {
                            "name": f"Invalid Slot {index}",
                            "phone": phone,
                            "service": self.service.pk,
                            "staff": self.staff.pk,
                            "start_at": raw_start,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, expected_message)
                    self.assertContains(response, f'value="Invalid Slot {index}"')
                    self.assertContains(response, f'value="{phone}"')
                    self.assertFalse(
                        Customer.objects.filter(phone=normalize_phone(phone)).exists()
                    )

        self.assertEqual(Appointment.objects.count(), 0)

    def test_invalid_phone_is_shown_as_a_message_without_creating_customer(self):
        chosen = self.get_slots()[2]
        customers_before = Customer.objects.count()
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                {
                    "name": "Bad Phone Guest",
                    "phone": "12345",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Phone number must be a Nigerian number")
        self.assertContains(response, 'value="Bad Phone Guest"')
        self.assertContains(response, 'value="12345"')
        self.assertEqual(Customer.objects.count(), customers_before)
        self.assertEqual(Appointment.objects.count(), 0)

    def test_inactive_staff_or_service_cannot_be_booked(self):
        chosen = self.get_slots()[2]
        self.service.active = False
        self.service.save(update_fields=["active"])
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                {
                    "name": "Inactive Service Guest",
                    "phone": "08066665555",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")
        self.assertFalse(Customer.objects.filter(phone="+2348066665555").exists())
        self.assertEqual(Appointment.objects.count(), 0)

        self.service.active = True
        self.service.save(update_fields=["active"])
        self.staff.active = False
        self.staff.save(update_fields=["active"])
        with self.at(NOW):
            response = self.client.post(
                "/book/",
                {
                    "name": "Inactive Staff Guest",
                    "phone": "08066665555",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")
        self.assertFalse(Customer.objects.filter(phone="+2348066665555").exists())
        self.assertEqual(Appointment.objects.count(), 0)

    def test_book_csrf_is_enforced(self):
        chosen = self.get_slots()[2]
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        page = csrf_client.get(
            f"/book/?service={self.service.pk}&staff={self.staff.pk}&date=2030-01-10"
        )
        self.assertEqual(page.status_code, 200)
        token = self.hidden_csrf(page)
        data = {
            "name": "CSRF Guest",
            "phone": "08044445555",
            "service": self.service.pk,
            "staff": self.staff.pk,
            "start_at": chosen.isoformat(),
        }

        rejected = csrf_client.post("/book/", data)
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(Appointment.objects.count(), 0)

        accepted = csrf_client.post("/book/", {**data, "csrfmiddlewaretoken": token})
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(Appointment.objects.count(), 1)


class ActionViewTests(FrontDeskTestCase):
    def test_get_confirmation_pages_ask_and_never_change_state(self):
        held = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW + timedelta(hours=2),
            hold_expires_at=NOW + timedelta(minutes=5),
        )
        confirmed_past = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW - timedelta(hours=1),
            staff=self.other_staff,
        )
        confirmed_future = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=4),
            staff=Staff.objects.create(name="Future Staff"),
        )

        cases = [
            ("cancel", held, AppointmentStatus.HELD, "Cancel appointment?"),
            ("cancel", confirmed_past, AppointmentStatus.CONFIRMED, "Cancel appointment?"),
            ("complete", confirmed_past, AppointmentStatus.CONFIRMED, "Complete appointment?"),
            ("no-show", confirmed_past, AppointmentStatus.CONFIRMED, "Mark appointment as no-show?"),
            ("cancel", confirmed_future, AppointmentStatus.CONFIRMED, "Cancel appointment?"),
        ]
        with self.at(NOW):
            for action, appointment, original_status, title in cases:
                with self.subTest(action=action, appointment=appointment.pk):
                    response = self.client.get(
                        f"/appointments/{appointment.pk}/{action}/"
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, title)
                    self.assertContains(response, 'method="post"')
                    self.assertContains(response, "csrfmiddlewaretoken")
                    self.assertContains(response, appointment.customer.name)
                    self.assertNotContains(response, "<script")
                    appointment.refresh_from_db()
                    self.assertEqual(appointment.status, original_status)

    def test_successful_actions_update_status_and_redirect_to_appointment_day(self):
        held = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=datetime(2030, 1, 10, 11, 0, tzinfo=LAGOS),
            hold_expires_at=NOW + timedelta(minutes=5),
        )
        confirmed_complete = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 10, 8, 0, tzinfo=LAGOS),
            staff=self.other_staff,
        )
        confirmed_no_show = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 10, 7, 30, tzinfo=LAGOS),
            staff=Staff.objects.create(name="NoShow Staff"),
        )

        with self.at(NOW):
            cancel_response = self.client.post(
                f"/appointments/{held.pk}/cancel/", follow=True
            )
            complete_response = self.client.post(
                f"/appointments/{confirmed_complete.pk}/complete/", follow=True
            )
            no_show_response = self.client.post(
                f"/appointments/{confirmed_no_show.pk}/no-show/", follow=True
            )

        self.assertRedirects(
            cancel_response,
            "/?date=2030-01-10",
            fetch_redirect_response=False,
        )
        self.assertContains(cancel_response, "Appointment cancelled.")
        self.assertContains(complete_response, "Appointment marked as completed.")
        self.assertContains(no_show_response, "Appointment marked as no-show.")

        for appointment, expected in (
            (held, AppointmentStatus.CANCELLED),
            (confirmed_complete, AppointmentStatus.COMPLETED),
            (confirmed_no_show, AppointmentStatus.NO_SHOW),
        ):
            appointment.refresh_from_db()
            self.assertEqual(appointment.status, expected)

    def test_cancel_confirmed_appointment_succeeds(self):
        confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
        )
        with self.at(NOW):
            response = self.client.post(f"/appointments/{confirmed.pk}/cancel/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-10")
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, AppointmentStatus.CANCELLED)

    def test_complete_and_no_show_allowed_at_exact_start_time(self):
        confirmed_complete = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW,
            staff=self.other_staff,
        )
        confirmed_no_show = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW,
            staff=Staff.objects.create(name="Exact Start Staff"),
        )
        with self.at(NOW):
            complete_response = self.client.post(
                f"/appointments/{confirmed_complete.pk}/complete/"
            )
            no_show_response = self.client.post(
                f"/appointments/{confirmed_no_show.pk}/no-show/"
            )
        self.assertEqual(complete_response.status_code, 302)
        self.assertEqual(no_show_response.status_code, 302)
        confirmed_complete.refresh_from_db()
        confirmed_no_show.refresh_from_db()
        self.assertEqual(confirmed_complete.status, AppointmentStatus.COMPLETED)
        self.assertEqual(confirmed_no_show.status, AppointmentStatus.NO_SHOW)

    def test_booking_errors_are_shown_as_messages_never_500(self):
        future_confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
        )
        completed = self.make_appointment(
            status=AppointmentStatus.COMPLETED,
            start_at=NOW - timedelta(hours=2),
            staff=self.other_staff,
        )
        held_past = self.make_appointment(
            status=AppointmentStatus.HELD,
            start_at=NOW - timedelta(minutes=30),
            hold_expires_at=NOW + timedelta(minutes=5),
            staff=Staff.objects.create(name="Held Staff"),
        )

        cases = [
            (
                "complete",
                future_confirmed,
                "Cannot mark appointment as COMPLETED before its start time.",
                AppointmentStatus.CONFIRMED,
            ),
            (
                "no-show",
                future_confirmed,
                "Cannot mark appointment as NO_SHOW before its start time.",
                AppointmentStatus.CONFIRMED,
            ),
            (
                "cancel",
                completed,
                "Cannot transition from COMPLETED to CANCELLED.",
                AppointmentStatus.COMPLETED,
            ),
            (
                "complete",
                held_past,
                "Cannot transition from HELD to COMPLETED.",
                AppointmentStatus.HELD,
            ),
            (
                "no-show",
                held_past,
                "Cannot transition from HELD to NO_SHOW.",
                AppointmentStatus.HELD,
            ),
        ]

        with self.at(NOW):
            for action, appointment, expected_message, original_status in cases:
                with self.subTest(action=action, appointment=appointment.pk):
                    response = self.client.post(
                        f"/appointments/{appointment.pk}/{action}/"
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, expected_message)
                    appointment.refresh_from_db()
                    self.assertEqual(appointment.status, original_status)

    def test_cancel_twice_is_rejected_and_never_500(self):
        confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW + timedelta(hours=2),
        )
        with self.at(NOW):
            first = self.client.post(f"/appointments/{confirmed.pk}/cancel/")
            second = self.client.post(f"/appointments/{confirmed.pk}/cancel/")
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "Cannot transition from CANCELLED to CANCELLED.")
        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, AppointmentStatus.CANCELLED)

    def test_unknown_appointment_returns_404_for_get_and_post(self):
        for action in ("cancel", "complete", "no-show"):
            for method in ("get", "post"):
                with self.subTest(action=action, method=method):
                    response = getattr(self.client, method)(
                        f"/appointments/999999/{action}/"
                    )
                    self.assertEqual(response.status_code, 404)

    def test_redirect_uses_lagos_day_not_utc_day(self):
        # 23:30 UTC Jan 10 is 00:30 Lagos on Jan 11.
        appointment = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=datetime(2030, 1, 10, 23, 30, tzinfo=UTC),
        )
        now = datetime(2030, 1, 11, 0, 45, tzinfo=LAGOS)
        with self.at(now):
            response = self.client.post(f"/appointments/{appointment.pk}/complete/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?date=2030-01-11")

    def test_action_csrf_is_enforced(self):
        confirmed = self.make_appointment(
            status=AppointmentStatus.CONFIRMED,
            start_at=NOW - timedelta(hours=1),
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        page = csrf_client.get(f"/appointments/{confirmed.pk}/complete/")
        self.assertEqual(page.status_code, 200)
        token = self.hidden_csrf(page)

        with self.at(NOW):
            rejected = csrf_client.post(f"/appointments/{confirmed.pk}/complete/")
            self.assertEqual(rejected.status_code, 403)
            confirmed.refresh_from_db()
            self.assertEqual(confirmed.status, AppointmentStatus.CONFIRMED)

            accepted = csrf_client.post(
                f"/appointments/{confirmed.pk}/complete/",
                {"csrfmiddlewaretoken": token},
            )
            self.assertEqual(accepted.status_code, 302)

        confirmed.refresh_from_db()
        self.assertEqual(confirmed.status, AppointmentStatus.COMPLETED)

    def test_logout_csrf_is_enforced(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        page = csrf_client.get("/book/")
        token = self.hidden_csrf(page)

        rejected = csrf_client.post("/accounts/logout/")
        self.assertEqual(rejected.status_code, 403)
        self.assertIn("_auth_user_id", csrf_client.session)

        accepted = csrf_client.post(
            "/accounts/logout/", {"csrfmiddlewaretoken": token}
        )
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(accepted.url, "/accounts/login/")
        self.assertNotIn("_auth_user_id", csrf_client.session)


class ServiceIntegrationThroughViewsTests(FrontDeskTestCase):
    def test_booking_flow_then_cancel_frees_slot_for_rebooking(self):
        chosen = available_slots(self.staff, self.service, TODAY, NOW)[2]
        with self.at(NOW):
            booked = self.client.post(
                "/book/",
                {
                    "name": "First Guest",
                    "phone": "08011111111",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )
            self.assertEqual(booked.status_code, 302)
            appointment = Appointment.objects.get()
            cancelled = self.client.post(f"/appointments/{appointment.pk}/cancel/")
            self.assertEqual(cancelled.status_code, 302)

            slots_page = self.client.get(
                f"/book/?service={self.service.pk}&staff={self.staff.pk}&date=2030-01-10"
            )
            self.assertIn(chosen, slots_page.context["slots"])

            rebooked = self.client.post(
                "/book/",
                {
                    "name": "Second Guest",
                    "phone": "08022222222",
                    "service": self.service.pk,
                    "staff": self.staff.pk,
                    "start_at": chosen.isoformat(),
                },
            )
            self.assertEqual(rebooked.status_code, 302)

        self.assertEqual(Appointment.objects.count(), 2)
        self.assertEqual(
            Appointment.objects.filter(status=AppointmentStatus.CANCELLED).count(), 1
        )
        self.assertEqual(
            Appointment.objects.filter(status=AppointmentStatus.HELD).count(), 1
        )
