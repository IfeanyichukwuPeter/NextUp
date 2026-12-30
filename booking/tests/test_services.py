from datetime import datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import PROTECT
from django.db.models.deletion import ProtectedError
from django.db.models.signals import post_save
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from booking import services
from booking.admin import AppointmentAdmin
from booking.models import Appointment, AppointmentStatus, Customer, Service, Staff
from booking.services import (
    BookingError,
    available_slots,
    book_confirmed,
    cancel,
    complete,
    confirm,
    create_hold,
    is_slot_free,
    mark_no_show,
    normalize_phone,
)

LAGOS = ZoneInfo("Africa/Lagos")


class PhoneAndModelTests(TestCase):
    def test_settings_timezone_and_sqlite_mode(self):
        self.assertEqual(settings.TIME_ZONE, "Africa/Lagos")
        self.assertTrue(settings.USE_TZ)
        engine = settings.DATABASES["default"]["ENGINE"]
        if engine.endswith("sqlite3"):
            self.assertEqual(
                settings.DATABASES["default"]["OPTIONS"]["transaction_mode"],
                "IMMEDIATE",
            )
        else:
            self.assertNotIn(
                "transaction_mode",
                settings.DATABASES["default"].get("OPTIONS", {}),
            )

    def test_normalize_phone_accepts_supported_prefixes(self):
        for raw in ("08012345678", "2348012345678", "+2348012345678"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_phone(raw), "+2348012345678")

    def test_normalize_phone_rejects_other_formats(self):
        invalid_values = [
            "",
            "12345678901",
            "0801234567",
            "080123456789",
            "07012345678",
            "+23408012345678",
            "+23480123456",
            "234801234567",
            "08012 345678",
            "080-12345678",
            "0801234567a",
            " +23480123456789 ",
            "+234 8012345678",
            None,
            8012345678,
        ]
        for raw in invalid_values:
            with self.subTest(raw=raw):
                self.assertIsInstance(BookingError("x"), ValueError)
                with self.assertRaises(ValueError):
                    normalize_phone(raw)

    def test_customer_phone_is_stored_normalized_and_unique(self):
        customer = Customer.objects.create(name="Ada", phone="08012345678")
        customer.refresh_from_db()
        self.assertEqual(customer.phone, "+2348012345678")

        for duplicate in ("2348012345678", "+2348012345678"):
            with self.subTest(duplicate=duplicate):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Customer.objects.create(name="Other", phone=duplicate)

    def test_customer_clean_normalizes_and_rejects_bad_phone(self):
        customer = Customer(name="Ada", phone="2348012345678")
        customer.full_clean()
        self.assertEqual(customer.phone, "+2348012345678")

        bad = Customer(name="Bad", phone="12345")
        with self.assertRaises(ValidationError):
            bad.full_clean()

    def test_service_constraints(self):
        valid = Service(
            name="Braids", duration_minutes=60, price_kobo=10000, deposit_kobo=10000
        )
        valid.full_clean()
        valid.save()

        with self.assertRaises(ValidationError):
            Service(
                name="Zero", duration_minutes=0, price_kobo=5000, deposit_kobo=1000
            ).full_clean()

        with self.assertRaises(ValidationError):
            Service(
                name="TooMuch",
                duration_minutes=30,
                price_kobo=5000,
                deposit_kobo=5001,
            ).full_clean()

        with self.assertRaises(IntegrityError), transaction.atomic():
            Service(
                name="ZeroDB", duration_minutes=0, price_kobo=5000, deposit_kobo=1000
            ).save()

        with self.assertRaises(IntegrityError), transaction.atomic():
            Service(
                name="DepositDB",
                duration_minutes=30,
                price_kobo=5000,
                deposit_kobo=6000,
            ).save()

    def test_appointment_fields_and_protected_foreign_keys(self):
        field = Appointment._meta.get_field
        for name in ("customer", "staff", "service"):
            self.assertEqual(field(name).remote_field.on_delete, PROTECT)
        self.assertTrue(field("hold_expires_at").null)

        statuses = {choice.value for choice in AppointmentStatus}
        self.assertEqual(
            statuses,
            {"HELD", "CONFIRMED", "CANCELLED", "COMPLETED", "NO_SHOW", "EXPIRED"},
        )

        now = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
        customer = Customer.objects.create(name="Ada", phone="08012345678")
        staff = Staff.objects.create(name="Tola")
        service = Service.objects.create(
            name="Cut", duration_minutes=60, price_kobo=5000, deposit_kobo=2000
        )
        appointment = create_hold(customer, staff, service, now + timedelta(hours=1), now)

        for protected in (customer, staff, service):
            with self.subTest(model=type(protected).__name__):
                with self.assertRaises(ProtectedError), transaction.atomic():
                    protected.delete()
        self.assertTrue(Appointment.objects.filter(pk=appointment.pk).exists())

    def test_admin_registration_and_readonly_status(self):
        for model in (Service, Staff, Customer, Appointment):
            self.assertIn(model, admin.site._registry)

        model_admin = admin.site._registry[Appointment]
        self.assertIsInstance(model_admin, AppointmentAdmin)
        self.assertIn("status", model_admin.readonly_fields)
        self.assertIn("status", model_admin.get_readonly_fields(request=None))

        superuser = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="secret-pass"
        )
        request = RequestFactory().get("/admin/booking/appointment/1/change/")
        request.user = superuser
        form_class = model_admin.get_form(request)
        self.assertNotIn("status", form_class.base_fields)

        now = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
        customer = Customer.objects.create(name="Ada", phone="08012345678")
        staff = Staff.objects.create(name="Tola")
        service = Service.objects.create(
            name="Cut", duration_minutes=60, price_kobo=5000, deposit_kobo=2000
        )
        appointment = create_hold(customer, staff, service, now + timedelta(hours=1), now)
        confirm(appointment, now + timedelta(minutes=1))

        self.client.force_login(superuser)

        def split_dt(value):
            local = value.astimezone(LAGOS)
            return {
                "0": local.strftime("%Y-%m-%d"),
                "1": local.strftime("%H:%M:%S"),
            }

        data = {
            "customer": customer.pk,
            "staff": staff.pk,
            "service": service.pk,
            "deposit_kobo": appointment.deposit_kobo,
            "status": AppointmentStatus.CANCELLED,
            "_save": "Save",
        }
        for name, value in (
            ("start_at", appointment.start_at),
            ("end_at", appointment.end_at),
            ("hold_expires_at", appointment.hold_expires_at),
            ("created_at", appointment.created_at),
        ):
            for suffix, part in split_dt(value).items():
                data[f"{name}_{suffix}"] = part

        response = self.client.post(
            f"/admin/booking/appointment/{appointment.pk}/change/", data=data
        )
        self.assertEqual(response.status_code, 302)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)


class BookingTestCase(TestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 10, 9, 0, tzinfo=LAGOS)
        self.customer = Customer.objects.create(name="Ada", phone="08012345678")
        self.other_customer = Customer.objects.create(name="Bola", phone="08087654321")
        self.staff = Staff.objects.create(name="Tola")
        self.other_staff = Staff.objects.create(name="Kemi")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=15000,
            deposit_kobo=5000,
        )

    def make_hold(self, start_offset=timedelta(hours=1), staff=None, customer=None, now=None):
        staff = staff or self.staff
        customer = customer or self.customer
        return create_hold(
            customer,
            staff,
            self.service,
            (now or self.now) + start_offset,
            now or self.now,
        )


class SlotAvailabilityTests(BookingTestCase):
    def test_partial_and_full_overlaps_block(self):
        # Existing appointment runs 10:00-11:00 (start_at=09:00, +1h offset).
        existing_start = self.now + timedelta(hours=1)
        existing_end = existing_start + timedelta(minutes=60)
        create_hold(self.customer, self.staff, self.service, existing_start, self.now)

        overlapping_windows = [
            (existing_start, existing_end),  # exact
            (existing_start - timedelta(minutes=30), existing_start + timedelta(minutes=30)),
            (existing_end - timedelta(minutes=30), existing_end + timedelta(minutes=30)),
            (existing_start + timedelta(minutes=15), existing_end - timedelta(minutes=15)),
            (existing_start - timedelta(minutes=15), existing_end + timedelta(minutes=15)),
        ]
        for start_at, end_at in overlapping_windows:
            with self.subTest(start_at=start_at, end_at=end_at):
                self.assertFalse(is_slot_free(self.staff, start_at, end_at, self.now))

    def test_back_to_back_allowed(self):
        start = self.now + timedelta(hours=1)
        end = start + timedelta(minutes=60)
        create_hold(self.customer, self.staff, self.service, start, self.now)

        self.assertTrue(is_slot_free(self.staff, start - timedelta(minutes=60), start, self.now))
        self.assertTrue(is_slot_free(self.staff, end, end + timedelta(minutes=60), self.now))

        before = create_hold(
            self.other_customer,
            self.staff,
            self.service,
            start - timedelta(minutes=60),
            self.now,
        )
        after = create_hold(
            self.other_customer,
            self.staff,
            self.service,
            end,
            self.now,
        )
        self.assertEqual(before.end_at, start)
        self.assertEqual(after.start_at, end)

    def test_same_time_with_different_staff_is_allowed(self):
        start = self.now + timedelta(hours=2)
        first = create_hold(self.customer, self.staff, self.service, start, self.now)
        second = create_hold(
            self.other_customer, self.other_staff, self.service, start, self.now
        )

        self.assertFalse(is_slot_free(self.staff, first.start_at, first.end_at, self.now))
        self.assertTrue(
            is_slot_free(
                Staff.objects.create(name="Third"),
                start,
                first.end_at,
                self.now,
            )
        )
        self.assertEqual(first.start_at, second.start_at)
        self.assertFalse(is_slot_free(self.other_staff, start, second.end_at, self.now))

    def test_blocking_statuses(self):
        start = self.now + timedelta(hours=1)
        end = start + timedelta(minutes=60)
        expiry = self.now + timedelta(minutes=10)

        for status in (
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        ):
            with self.subTest(status=status):
                appointment = Appointment.objects.create(
                    customer=self.customer,
                    staff=self.staff,
                    service=self.service,
                    start_at=start,
                    end_at=end,
                    status=status,
                    deposit_kobo=self.service.deposit_kobo,
                )
                self.assertFalse(is_slot_free(self.staff, start, end, self.now))
                appointment.delete()

        for expires_at, expected_free in (
            (expiry, False),
            (self.now + timedelta(microseconds=1), False),
            (self.now, True),
            (self.now - timedelta(minutes=1), True),
        ):
            with self.subTest(hold_expires_at=expires_at):
                appointment = Appointment.objects.create(
                    customer=self.customer,
                    staff=self.staff,
                    service=self.service,
                    start_at=start,
                    end_at=end,
                    status=AppointmentStatus.HELD,
                    hold_expires_at=expires_at,
                    deposit_kobo=self.service.deposit_kobo,
                )
                self.assertEqual(
                    is_slot_free(self.staff, start, end, self.now), expected_free
                )
                appointment.delete()

        for status in (AppointmentStatus.CANCELLED, AppointmentStatus.EXPIRED):
            with self.subTest(status=status):
                appointment = Appointment.objects.create(
                    customer=self.customer,
                    staff=self.staff,
                    service=self.service,
                    start_at=start,
                    end_at=end,
                    status=status,
                    hold_expires_at=expiry,
                    deposit_kobo=self.service.deposit_kobo,
                )
                self.assertTrue(is_slot_free(self.staff, start, end, self.now))
                appointment.delete()

    def test_expired_hold_frees_slot(self):
        start = self.now + timedelta(hours=1)
        end = start + timedelta(minutes=60)
        hold = self.make_hold(start_offset=timedelta(hours=1))

        just_before_expiry = self.now + timedelta(minutes=9, seconds=59)
        self.assertFalse(is_slot_free(self.staff, start, end, just_before_expiry))

        at_expiry = hold.hold_expires_at
        self.assertTrue(is_slot_free(self.staff, start, end, at_expiry))
        new_hold = create_hold(self.other_customer, self.staff, self.service, start, at_expiry)
        self.assertEqual(new_hold.status, AppointmentStatus.HELD)
        self.assertFalse(is_slot_free(self.staff, start, end, at_expiry))

    def test_cancel_frees_slot_for_held_and_confirmed(self):
        for confirm_first in (False, True):
            with self.subTest(confirm_first=confirm_first):
                # Use distinct staff per subTest so both runs start from a free calendar.
                staff = Staff.objects.create(name=f"Staff {confirm_first}")
                start = self.now + timedelta(hours=1)
                hold = create_hold(self.customer, staff, self.service, start, self.now)
                if confirm_first:
                    confirm(hold, self.now + timedelta(minutes=1))
                cancel(hold, self.now + timedelta(minutes=2))

                self.assertTrue(
                    is_slot_free(staff, start, start + timedelta(minutes=60), self.now)
                )
                replacement = create_hold(
                    self.other_customer, staff, self.service, start, self.now + timedelta(minutes=3)
                )
                self.assertEqual(replacement.status, AppointmentStatus.HELD)

    def test_cancelled_and_expired_statuses_do_not_block(self):
        start = self.now + timedelta(hours=1)
        end = start + timedelta(minutes=60)
        hold = self.make_hold()
        cancel(hold, self.now)
        self.assertTrue(is_slot_free(self.staff, start, end, self.now))

        expired_hold = self.make_hold(start_offset=timedelta(hours=3))
        with self.assertRaises(BookingError):
            confirm(expired_hold, expired_hold.hold_expires_at)
        self.assertEqual(expired_hold.status, AppointmentStatus.EXPIRED)
        self.assertTrue(is_slot_free(self.staff, expired_hold.start_at, expired_hold.end_at, self.now))

    def test_is_slot_free_rejects_naive_datetimes(self):
        aware_start = self.now + timedelta(hours=1)
        aware_end = aware_start + timedelta(minutes=60)
        naive = datetime(2030, 1, 10, 10, 0)

        with self.assertRaises(ValueError):
            is_slot_free(self.staff, naive, aware_end, self.now)
        with self.assertRaises(ValueError):
            is_slot_free(self.staff, aware_start, naive, self.now)
        with self.assertRaises(ValueError):
            is_slot_free(self.staff, aware_start, aware_end, naive)


class CreateHoldTests(BookingTestCase):
    def test_create_hold_sets_expected_fields_and_deposit_snapshot(self):
        start = self.now + timedelta(hours=2)
        hold = create_hold(self.customer, self.staff, self.service, start, self.now)

        self.assertEqual(hold.status, AppointmentStatus.HELD)
        self.assertEqual(hold.start_at, start)
        self.assertEqual(hold.end_at, start + timedelta(minutes=self.service.duration_minutes))
        self.assertEqual(settings.HOLD_MINUTES, 30)
        self.assertEqual(
            hold.hold_expires_at,
            self.now + timedelta(minutes=settings.HOLD_MINUTES),
        )
        self.assertEqual(hold.deposit_kobo, self.service.deposit_kobo)
        self.assertEqual(hold.created_at, self.now)

        self.service.deposit_kobo = 999
        self.service.save(update_fields=["deposit_kobo"])
        hold.refresh_from_db()
        self.assertEqual(hold.deposit_kobo, 5000)

    def test_create_hold_rejects_past_start_and_allows_now(self):
        with self.assertRaises(BookingError):
            create_hold(self.customer, self.staff, self.service, self.now - timedelta(seconds=1), self.now)
        self.assertEqual(Appointment.objects.count(), 0)

        allowed = create_hold(self.customer, self.staff, self.service, self.now, self.now)
        self.assertEqual(allowed.start_at, self.now)

    def test_create_hold_rejects_naive_datetimes(self):
        naive_start = datetime(2030, 1, 10, 11, 0)
        naive_now = datetime(2030, 1, 10, 9, 0)

        with self.assertRaises(ValueError):
            create_hold(self.customer, self.staff, self.service, naive_start, self.now)
        with self.assertRaises(ValueError):
            create_hold(
                self.customer,
                self.staff,
                self.service,
                self.now + timedelta(hours=2),
                naive_now,
            )
        self.assertEqual(Appointment.objects.count(), 0)

    def test_create_hold_rejects_inactive_staff_or_service(self):
        self.staff.active = False
        self.staff.save(update_fields=["active"])
        with self.assertRaises(BookingError):
            create_hold(
                self.customer, self.staff, self.service, self.now + timedelta(hours=2), self.now
            )
        self.assertTrue(
            is_slot_free(
                self.staff,
                self.now + timedelta(hours=2),
                self.now + timedelta(hours=3),
                self.now,
            )
        )

        self.staff.active = True
        self.staff.save(update_fields=["active"])
        self.service.active = False
        self.service.save(update_fields=["active"])
        with self.assertRaises(BookingError):
            create_hold(
                self.customer, self.staff, self.service, self.now + timedelta(hours=2), self.now
            )
        self.assertEqual(Appointment.objects.count(), 0)

    def test_create_hold_rejects_overlapping_existing_booking(self):
        start = self.now + timedelta(hours=2)
        create_hold(self.customer, self.staff, self.service, start, self.now)
        with self.assertRaises(BookingError):
            create_hold(
                self.other_customer,
                self.staff,
                self.service,
                start + timedelta(minutes=20),
                self.now,
            )
        self.assertEqual(Appointment.objects.count(), 1)

    def test_create_hold_checks_and_inserts_in_one_atomic_block(self):
        real_is_slot_free = services.is_slot_free
        check_in_atomic = []
        insert_in_atomic = []

        def checking_is_slot_free(*args, **kwargs):
            check_in_atomic.append(connection.in_atomic_block)
            return real_is_slot_free(*args, **kwargs)

        def on_appointment_saved(sender, **kwargs):
            if sender is Appointment:
                insert_in_atomic.append(connection.in_atomic_block)

        post_save.connect(on_appointment_saved)
        self.addCleanup(post_save.disconnect, on_appointment_saved)

        with mock.patch(
            "booking.services.is_slot_free", side_effect=checking_is_slot_free
        ), mock.patch(
            "booking.services.transaction.atomic", wraps=transaction.atomic
        ) as atomic_mock:
            create_hold(
                self.customer,
                self.staff,
                self.service,
                self.now + timedelta(hours=2),
                self.now,
            )

        self.assertEqual(atomic_mock.call_count, 1)
        self.assertEqual(check_in_atomic, [True])
        self.assertEqual(insert_in_atomic, [True])


class TransitionTests(BookingTestCase):
    def make_appointment_in_status(self, status, start_offset=timedelta(hours=2), staff=None):
        staff = staff or Staff.objects.create(name=f"{status}-{Appointment.objects.count()}")
        start = self.now + start_offset
        appointment = Appointment.objects.create(
            customer=self.customer,
            staff=staff,
            service=self.service,
            start_at=start,
            end_at=start + timedelta(minutes=self.service.duration_minutes),
            status=status,
            hold_expires_at=self.now + timedelta(minutes=10),
            deposit_kobo=self.service.deposit_kobo,
        )
        return appointment

    def test_allowed_transitions_succeed(self):
        unexpired = self.now + timedelta(minutes=5)

        hold = self.make_hold()
        self.assertIs(confirm(hold, unexpired), hold)
        self.assertEqual(hold.status, AppointmentStatus.CONFIRMED)
        hold.refresh_from_db()
        self.assertEqual(hold.status, AppointmentStatus.CONFIRMED)

        for action, expected in (
            (cancel, AppointmentStatus.CANCELLED),
            (complete, AppointmentStatus.COMPLETED),
            (mark_no_show, AppointmentStatus.NO_SHOW),
        ):
            with self.subTest(action=action.__name__, source=AppointmentStatus.CONFIRMED):
                apt = self.make_appointment_in_status(AppointmentStatus.CONFIRMED)
                action_time = (
                    apt.start_at
                    if expected in {AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW}
                    else self.now + timedelta(minutes=5)
                )
                result = action(apt, action_time)
                self.assertIs(result, apt)
                self.assertEqual(result.status, expected)
                apt.refresh_from_db()
                self.assertEqual(apt.status, expected)

        held_to_cancel = self.make_hold(staff=Staff.objects.create(name="Another"))
        cancel(held_to_cancel, self.now + timedelta(minutes=1))
        self.assertEqual(held_to_cancel.status, AppointmentStatus.CANCELLED)

    def test_all_other_transitions_raise_and_preserve_status(self):
        actions = {
            AppointmentStatus.CONFIRMED: confirm,
            AppointmentStatus.CANCELLED: cancel,
            AppointmentStatus.COMPLETED: complete,
            AppointmentStatus.NO_SHOW: mark_no_show,
        }
        allowed = {
            AppointmentStatus.HELD: {
                AppointmentStatus.CONFIRMED,
                AppointmentStatus.CANCELLED,
            },
            AppointmentStatus.CONFIRMED: {
                AppointmentStatus.CANCELLED,
                AppointmentStatus.COMPLETED,
                AppointmentStatus.NO_SHOW,
            },
        }

        for source in AppointmentStatus:
            for target, action in actions.items():
                if target in allowed.get(source, set()):
                    continue
                with self.subTest(source=source, target=target):
                    apt = self.make_appointment_in_status(source)
                    # Use a time that satisfies hold expiry and the start-time rule so
                    # only the state machine can reject the transition.
                    if target in {AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW}:
                        action_time = apt.start_at
                    else:
                        action_time = self.now + timedelta(minutes=5)

                    with self.assertRaises(BookingError):
                        action(apt, action_time)
                    self.assertEqual(apt.status, source)
                    apt.refresh_from_db()
                    self.assertEqual(apt.status, source)

    def test_confirm_on_expired_hold_persists_expired_and_raises(self):
        hold = self.make_hold()
        expiry = hold.hold_expires_at

        with self.assertRaises(BookingError):
            confirm(hold, expiry)

        self.assertEqual(hold.status, AppointmentStatus.EXPIRED)
        self.assertEqual(
            Appointment.objects.get(pk=hold.pk).status, AppointmentStatus.EXPIRED
        )
        self.assertTrue(
            is_slot_free(self.staff, hold.start_at, hold.end_at, expiry)
        )

    def test_confirm_on_expired_hold_survives_enclosing_atomic_block(self):
        hold = self.make_hold()
        with transaction.atomic():
            try:
                confirm(hold, hold.hold_expires_at + timedelta(seconds=1))
            except BookingError:
                pass

        self.assertEqual(
            Appointment.objects.get(pk=hold.pk).status, AppointmentStatus.EXPIRED
        )

    def test_confirm_just_before_expiry_succeeds(self):
        hold = self.make_hold()
        confirm(hold, hold.hold_expires_at - timedelta(microseconds=1))
        hold.refresh_from_db()
        self.assertEqual(hold.status, AppointmentStatus.CONFIRMED)

    def test_complete_and_no_show_rejected_before_start(self):
        for action, target in (
            (complete, AppointmentStatus.COMPLETED),
            (mark_no_show, AppointmentStatus.NO_SHOW),
        ):
            for delta in (timedelta(days=-1), timedelta(seconds=-1)):
                with self.subTest(action=action.__name__, delta=delta):
                    apt = self.make_appointment_in_status(AppointmentStatus.CONFIRMED)
                    with self.assertRaises(BookingError):
                        action(apt, apt.start_at + delta)
                    apt.refresh_from_db()
                    self.assertEqual(apt.status, AppointmentStatus.CONFIRMED)

            for delta in (timedelta(0), timedelta(seconds=1)):
                with self.subTest(action=action.__name__, delta=delta):
                    apt = self.make_appointment_in_status(AppointmentStatus.CONFIRMED)
                    action(apt, apt.start_at + delta)
                    apt.refresh_from_db()
                    self.assertEqual(apt.status, target)

    def test_completed_and_no_show_block_slots(self):
        for action in (complete, mark_no_show):
            with self.subTest(action=action.__name__):
                staff = Staff.objects.create(name=action.__name__)
                apt = Appointment.objects.create(
                    customer=self.customer,
                    staff=staff,
                    service=self.service,
                    start_at=self.now + timedelta(hours=1),
                    end_at=self.now + timedelta(hours=2),
                    status=AppointmentStatus.CONFIRMED,
                    deposit_kobo=self.service.deposit_kobo,
                )
                action(apt, apt.start_at)
                self.assertFalse(is_slot_free(staff, apt.start_at, apt.end_at, self.now))

    def test_naive_now_rejected_for_state_changes(self):
        naive_now = datetime(2030, 1, 10, 9, 5)
        for action in (confirm, cancel, complete, mark_no_show):
            with self.subTest(action=action.__name__):
                source = (
                    AppointmentStatus.CONFIRMED
                    if action in (complete, mark_no_show)
                    else AppointmentStatus.HELD
                )
                apt = self.make_appointment_in_status(source)
                with self.assertRaises(ValueError):
                    action(apt, naive_now)
                apt.refresh_from_db()
                self.assertEqual(apt.status, source)

    def test_completed_and_cancelled_still_protect_relations(self):
        apt = self.make_appointment_in_status(AppointmentStatus.CONFIRMED)
        complete(apt, apt.start_at)
        with self.assertRaises(ProtectedError), transaction.atomic():
            apt.service.delete()


class AvailableSlotsTests(BookingTestCase):
    def test_grid_is_every_30_minutes_until_service_ends_by_19(self):
        early_now = self.now - timedelta(hours=2)  # 07:00 Lagos
        day = self.now.date()

        slots = available_slots(self.staff, self.service, day, early_now)

        self.assertEqual(len(slots), 19)  # 09:00 through 18:00 inclusive
        self.assertEqual(timezone.localtime(slots[0]).strftime("%H:%M"), "09:00")
        self.assertEqual(timezone.localtime(slots[-1]).strftime("%H:%M"), "18:00")
        self.assertTrue(all(timezone.is_aware(slot) for slot in slots))
        self.assertTrue(all(slot.utcoffset() == timedelta(hours=1) for slot in slots))
        self.assertTrue(
            all(
                timezone.localtime(slot).date() == day
                for slot in slots
            )
        )
        self.assertTrue(
            all(b - a == timedelta(minutes=30) for a, b in zip(slots, slots[1:]))
        )
        self.assertEqual(slots, sorted(slots))

    def test_service_must_finish_by_closing_time(self):
        day = self.now.date()
        early_now = self.now - timedelta(hours=2)

        class_90 = Service.objects.create(
            name="90 min", duration_minutes=90, price_kobo=20000, deposit_kobo=5000
        )
        slots_90 = available_slots(self.staff, class_90, day, early_now)
        self.assertEqual(timezone.localtime(slots_90[0]).strftime("%H:%M"), "09:00")
        self.assertEqual(timezone.localtime(slots_90[-1]).strftime("%H:%M"), "17:30")
        self.assertEqual(len(slots_90), 18)

        class_45 = Service.objects.create(
            name="45 min", duration_minutes=45, price_kobo=9000, deposit_kobo=2000
        )
        slots_45 = available_slots(self.staff, class_45, day, early_now)
        self.assertEqual(timezone.localtime(slots_45[-1]).strftime("%H:%M"), "18:00")
        self.assertEqual(len(slots_45), 19)

        too_long = Service.objects.create(
            name="All day", duration_minutes=630, price_kobo=90000, deposit_kobo=0
        )
        self.assertEqual(available_slots(self.staff, too_long, day, early_now), [])

    def test_excludes_past_slots_but_keeps_slot_starting_exactly_now(self):
        day = self.now.date()

        at_ten = datetime(2030, 1, 10, 10, 0, tzinfo=LAGOS)
        slots = available_slots(self.staff, self.service, day, at_ten)
        self.assertEqual(timezone.localtime(slots[0]).strftime("%H:%M"), "10:00")

        at_ten_fifteen = at_ten + timedelta(minutes=15)
        slots = available_slots(self.staff, self.service, day, at_ten_fifteen)
        self.assertEqual(timezone.localtime(slots[0]).strftime("%H:%M"), "10:30")

        after_last_slot = datetime(2030, 1, 10, 18, 0, 1, tzinfo=LAGOS)
        self.assertEqual(
            available_slots(self.staff, self.service, day, after_last_slot), []
        )

    def test_excludes_slots_blocked_by_active_appointments(self):
        day = self.now.date()
        early_now = self.now - timedelta(hours=2)  # before the 09:00 grid starts
        ten = datetime(2030, 1, 10, 10, 0, tzinfo=LAGOS)
        confirmed = Appointment.objects.create(
            customer=self.customer,
            staff=self.staff,
            service=self.service,
            start_at=ten + timedelta(hours=1),  # 11:00-12:00
            end_at=ten + timedelta(hours=2),
            status=AppointmentStatus.CONFIRMED,
            deposit_kobo=self.service.deposit_kobo,
        )

        slots = available_slots(self.staff, self.service, day, early_now)
        local_times = [timezone.localtime(slot).strftime("%H:%M") for slot in slots]

        # 10:00-11:00 is back-to-back and free; 10:30, 11:00 and 11:30 overlap.
        self.assertIn("10:00", local_times)
        self.assertNotIn("10:30", local_times)
        self.assertNotIn("11:00", local_times)
        self.assertNotIn("11:30", local_times)
        self.assertIn("12:00", local_times)

        cancel(confirmed, early_now)
        fresh = available_slots(self.staff, self.service, day, early_now)
        fresh_times = [timezone.localtime(slot).strftime("%H:%M") for slot in fresh]
        self.assertEqual(len(fresh), 19)
        self.assertIn("10:30", fresh_times)
        self.assertIn("11:00", fresh_times)

    def test_unexpired_hold_blocks_and_expired_hold_does_not(self):
        day = self.now.date()
        ten = datetime(2030, 1, 10, 10, 0, tzinfo=LAGOS)
        hold = create_hold(self.customer, self.staff, self.service, ten, self.now)

        before_expiry = available_slots(
            self.staff, self.service, day, self.now + timedelta(minutes=9)
        )
        self.assertNotIn(ten, before_expiry)

        at_expiry = hold.hold_expires_at
        after_expiry = available_slots(self.staff, self.service, day, at_expiry)
        self.assertIn(ten, after_expiry)

    def test_same_time_on_other_staff_is_still_available(self):
        day = self.now.date()
        early_now = self.now - timedelta(hours=2)
        ten = datetime(2030, 1, 10, 10, 0, tzinfo=LAGOS)
        create_hold(self.customer, self.staff, self.service, ten, early_now)

        self.assertNotIn(
            ten, available_slots(self.staff, self.service, day, early_now)
        )
        self.assertIn(
            ten, available_slots(self.other_staff, self.service, day, early_now)
        )

    def test_inactive_staff_or_service_has_no_slots(self):
        day = self.now.date()
        self.staff.active = False
        self.staff.save(update_fields=["active"])
        self.assertEqual(available_slots(self.staff, self.service, day, self.now), [])

        self.staff.active = True
        self.staff.save(update_fields=["active"])
        self.service.active = False
        self.service.save(update_fields=["active"])
        self.assertEqual(available_slots(self.staff, self.service, day, self.now), [])

    def test_naive_now_and_invalid_date_rejected(self):
        with self.assertRaises(ValueError):
            available_slots(
                self.staff, self.service, self.now.date(), datetime(2030, 1, 10, 9, 0)
            )
        with self.assertRaises(ValueError):
            available_slots(
                self.staff,
                self.service,
                datetime(2030, 1, 10, 9, 0),
                self.now,
            )

    @override_settings(
        BOOKING_OPEN_TIME=time(10, 0),
        BOOKING_CLOSE_TIME=time(16, 0),
        BOOKING_SLOT_MINUTES=60,
    )
    def test_settings_control_the_booking_window_and_grid(self):
        day = self.now.date()
        early_now = self.now - timedelta(hours=2)

        slots = available_slots(self.staff, self.service, day, early_now)
        local_times = [timezone.localtime(slot).strftime("%H:%M") for slot in slots]
        self.assertEqual(local_times, ["10:00", "11:00", "12:00", "13:00", "14:00", "15:00"])


class BookConfirmedTests(BookingTestCase):
    def test_creates_customer_and_confirmed_appointment(self):
        start = self.now + timedelta(hours=2)
        appointment = book_confirmed(
            "Ada Okafor", "08055556666", self.staff, self.service, start, self.now
        )

        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)
        self.assertEqual(appointment.start_at, start)
        self.assertEqual(appointment.end_at, start + timedelta(minutes=60))
        self.assertEqual(appointment.deposit_kobo, self.service.deposit_kobo)
        self.assertEqual(appointment.staff, self.staff)
        self.assertEqual(appointment.service, self.service)

        customer = Customer.objects.get(phone="+2348055556666")
        self.assertEqual(customer.name, "Ada Okafor")
        self.assertEqual(appointment.customer, customer)
        self.assertEqual(Appointment.objects.count(), 1)

    def test_existing_customer_is_reused_and_name_is_never_overwritten(self):
        self.customer.name = "Original Name"
        self.customer.save(update_fields=["name"])
        start = self.now + timedelta(hours=2)

        appointment = book_confirmed(
            "Different Name", "2348012345678", self.staff, self.service, start, self.now
        )

        self.customer.refresh_from_db()
        self.assertEqual(Customer.objects.count(), 2)  # self.customer + other_customer
        self.assertEqual(self.customer.name, "Original Name")
        self.assertEqual(appointment.customer_id, self.customer.pk)
        self.assertEqual(appointment.status, AppointmentStatus.CONFIRMED)

    def test_failed_booking_rolls_back_new_customer(self):
        start = self.now + timedelta(hours=2)
        book_confirmed("First", "08011111111", self.staff, self.service, start, self.now)
        customers_before = Customer.objects.count()
        appointments_before = Appointment.objects.count()

        with self.assertRaises(BookingError):
            book_confirmed(
                "Orphan Risk",
                "08099998888",
                self.staff,
                self.service,
                start + timedelta(minutes=15),
                self.now,
            )

        self.assertFalse(Customer.objects.filter(phone="+2348099998888").exists())
        self.assertEqual(Customer.objects.count(), customers_before)
        self.assertEqual(Appointment.objects.count(), appointments_before)

    def test_failed_booking_from_inactive_service_or_invalid_phone_leaves_no_customer(self):
        start = self.now + timedelta(hours=2)
        self.service.active = False
        self.service.save(update_fields=["active"])
        customers_before = Customer.objects.count()

        with self.assertRaises(BookingError):
            book_confirmed(
                "No Booking", "08077778888", self.staff, self.service, start, self.now
            )
        self.assertEqual(Customer.objects.count(), customers_before)
        self.assertFalse(Customer.objects.filter(phone="+2348077778888").exists())

        self.service.active = True
        self.service.save(update_fields=["active"])
        with self.assertRaises(ValueError):
            book_confirmed(
                "Bad Phone", "12345", self.staff, self.service, start, self.now
            )
        self.assertEqual(Customer.objects.count(), customers_before)
