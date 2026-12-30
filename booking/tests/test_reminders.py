from datetime import datetime, timedelta
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from booking import reminders
from booking.models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Reminder,
    ReminderKind,
    ReminderStatus,
    Service,
    Staff,
)

LAGOS = ZoneInfo("Africa/Lagos")
START = datetime(2030, 1, 11, 11, 0, tzinfo=LAGOS)
DAY_BEFORE_DUE = START - timedelta(hours=24)
TWO_HOURS_DUE = START - timedelta(hours=2)


class ReminderTestCase(TestCase):
    def setUp(self):
        self.staff = Staff.objects.create(name="Tola")
        self.service = Service.objects.create(
            name="Silk press",
            duration_minutes=60,
            price_kobo=1500000,
            deposit_kobo=500000,
        )
        self.counter = 0

    def customer(self, name=None, phone=None):
        self.counter += 1
        return Customer.objects.create(
            name=name or f"Guest {self.counter}",
            phone=phone or f"0809000{self.counter:04d}",
        )

    def make_appointment(
        self,
        *,
        start_at=START,
        created_at=None,
        status=AppointmentStatus.CONFIRMED,
        customer=None,
        staff=None,
        service=None,
    ):
        staff = staff or self.staff
        service = service or self.service
        created_at = (
            created_at
            if created_at is not None
            else start_at - timedelta(hours=48)
        )
        return Appointment.objects.create(
            customer=customer or self.customer(),
            staff=staff,
            service=service,
            start_at=start_at,
            end_at=start_at + timedelta(minutes=service.duration_minutes),
            status=status,
            hold_expires_at=None,
            deposit_kobo=service.deposit_kobo,
            created_at=created_at,
        )


class ReminderModelTests(ReminderTestCase):
    def test_model_defaults_choices_and_unique_constraint(self):
        self.assertEqual(
            {choice.value for choice in ReminderStatus},
            {"PENDING", "SENT", "FAILED"},
        )
        self.assertEqual(
            {choice.value for choice in ReminderKind},
            {"DAY_BEFORE", "TWO_HOURS"},
        )
        self.assertEqual(Reminder.Kind.DAY_BEFORE, ReminderKind.DAY_BEFORE)
        self.assertEqual(Reminder.Status.SENT, ReminderStatus.SENT)

        appointment = self.make_appointment()
        reminder = Reminder.objects.create(
            appointment=appointment, kind=ReminderKind.DAY_BEFORE
        )
        self.assertEqual(reminder.status, ReminderStatus.PENDING)
        self.assertEqual(reminder.attempts, 0)
        self.assertIsNone(reminder.sent_at)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reminder.objects.create(
                    appointment=appointment, kind=ReminderKind.DAY_BEFORE
                )


class ReminderWindowTests(ReminderTestCase):
    def test_each_window_edge(self):
        cases = [
            (DAY_BEFORE_DUE - timedelta(seconds=1), None),
            (DAY_BEFORE_DUE, ReminderKind.DAY_BEFORE),
            (TWO_HOURS_DUE - timedelta(seconds=1), ReminderKind.DAY_BEFORE),
            (TWO_HOURS_DUE, ReminderKind.TWO_HOURS),
            (START - timedelta(seconds=1), ReminderKind.TWO_HOURS),
            (START, None),
        ]
        for now, expected_kind in cases:
            with self.subTest(now=now, expected_kind=expected_kind):
                Reminder.objects.all().delete()
                Appointment.objects.all().delete()
                appointment = self.make_appointment()
                with mock.patch("booking.reminders.messaging.send") as send:
                    summary = reminders.send_due_reminders(now=now)
                if expected_kind is None:
                    self.assertEqual(send.call_count, 0)
                    self.assertEqual(summary["sent"], 0)
                    self.assertFalse(
                        Reminder.objects.filter(appointment=appointment).exists()
                    )
                else:
                    self.assertEqual(send.call_count, 1)
                    self.assertEqual(summary["sent"], 1)
                    reminder = Reminder.objects.get(appointment=appointment)
                    self.assertEqual(reminder.kind, expected_kind)
                    self.assertEqual(reminder.status, ReminderStatus.SENT)
                    self.assertEqual(reminder.attempts, 1)
                    self.assertEqual(reminder.sent_at, now)

    def test_late_booking_skips_kind_already_due_but_keeps_later_kind(self):
        created_at = START - timedelta(hours=12)
        appointment = self.make_appointment(created_at=created_at)
        with mock.patch("booking.reminders.messaging.send") as send:
            summary = reminders.send_due_reminders(now=created_at)
        self.assertEqual(send.call_count, 0)
        self.assertEqual(summary["sent"], 0)
        self.assertFalse(Reminder.objects.exists())

        # The two-hour due time is still in the future, so that kind is allowed.
        now = START - timedelta(hours=1)
        with mock.patch("booking.reminders.messaging.send") as send:
            summary = reminders.send_due_reminders(now=now)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(summary["sent"], 1)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.kind, ReminderKind.TWO_HOURS)
        self.assertEqual(reminder.status, ReminderStatus.SENT)

    def test_very_late_booking_skips_both_kinds(self):
        created_at = START - timedelta(minutes=30)
        appointment = self.make_appointment(created_at=created_at)
        with mock.patch("booking.reminders.messaging.send") as send:
            summaries = [
                reminders.send_due_reminders(now=created_at),
                reminders.send_due_reminders(
                    now=START - timedelta(minutes=10)
                ),
            ]
        self.assertEqual(send.call_count, 0)
        self.assertTrue(all(summary["sent"] == 0 for summary in summaries))
        self.assertFalse(Reminder.objects.filter(appointment=appointment).exists())

    def test_cancelled_booking_is_never_sent(self):
        appointment = self.make_appointment(status=AppointmentStatus.CANCELLED)
        pending = Reminder.objects.create(
            appointment=appointment, kind=ReminderKind.DAY_BEFORE
        )
        with mock.patch("booking.reminders.messaging.send") as send:
            summary = reminders.send_due_reminders(now=DAY_BEFORE_DUE)
        self.assertEqual(send.call_count, 0)
        self.assertEqual(summary["sent"], 0)
        pending.refresh_from_db()
        self.assertEqual(pending.status, ReminderStatus.PENDING)
        self.assertEqual(pending.attempts, 0)
        self.assertIsNone(pending.sent_at)

    def test_other_statuses_and_past_start_are_not_sent(self):
        for status in (
            AppointmentStatus.HELD,
            AppointmentStatus.EXPIRED,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        ):
            with self.subTest(status=status):
                appointment = self.make_appointment(status=status)
                with mock.patch("booking.reminders.messaging.send") as send:
                    reminders.send_due_reminders(now=DAY_BEFORE_DUE)
                self.assertEqual(send.call_count, 0)
                self.assertFalse(
                    Reminder.objects.filter(appointment=appointment).exists()
                )


class ReminderSendingTests(ReminderTestCase):
    def test_run_twice_sends_only_once(self):
        appointment = self.make_appointment()
        with mock.patch("booking.reminders.messaging.send") as send:
            first = reminders.send_due_reminders(now=DAY_BEFORE_DUE)
            second = reminders.send_due_reminders(now=DAY_BEFORE_DUE)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["sent"], 0)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.SENT)
        self.assertEqual(reminder.attempts, 1)

    def test_failure_marks_failed_and_retry_can_succeed(self):
        appointment = self.make_appointment()
        with mock.patch(
            "booking.reminders.messaging.send",
            side_effect=[RuntimeError("down"), None],
        ) as send:
            with self.assertLogs("booking.reminders", level="ERROR"):
                failed = reminders.send_due_reminders(now=DAY_BEFORE_DUE)
            reminder = Reminder.objects.get(appointment=appointment)
            self.assertEqual(failed["failed"], 1)
            self.assertEqual(reminder.status, ReminderStatus.FAILED)
            self.assertEqual(reminder.attempts, 1)
            self.assertIsNone(reminder.sent_at)

            later = DAY_BEFORE_DUE + timedelta(minutes=5)
            succeeded = reminders.send_due_reminders(now=later)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(succeeded["sent"], 1)
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, ReminderStatus.SENT)
        self.assertEqual(reminder.attempts, 2)
        self.assertEqual(reminder.sent_at, later)

    def test_retry_stops_at_three_attempts(self):
        appointment = self.make_appointment()
        with mock.patch(
            "booking.reminders.messaging.send",
            side_effect=RuntimeError("down"),
        ) as send:
            with self.assertLogs("booking.reminders", level="ERROR"):
                summaries = [
                    reminders.send_due_reminders(now=DAY_BEFORE_DUE)
                    for _ in range(4)
                ]
        self.assertEqual(send.call_count, 3)
        self.assertEqual(sum(tmp["failed"] for tmp in summaries), 3)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.FAILED)
        self.assertEqual(reminder.attempts, 3)
        self.assertIsNone(reminder.sent_at)

    def test_one_failure_does_not_stop_the_others(self):
        bad_customer = self.customer("Bad Phone", "08091111111")
        good_one = self.customer("Good One", "08092222222")
        good_two = self.customer("Good Two", "08093333333")
        bad = self.make_appointment(customer=bad_customer)
        first = self.make_appointment(customer=good_one)
        second = self.make_appointment(customer=good_two)

        def sender(phone, text):
            if phone == bad_customer.phone:
                raise RuntimeError("bad number")

        with mock.patch(
            "booking.reminders.messaging.send", side_effect=sender
        ) as send:
            with self.assertLogs("booking.reminders", level="ERROR"):
                summary = reminders.send_due_reminders(now=DAY_BEFORE_DUE)

        self.assertEqual(send.call_count, 3)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["failed"], 1)
        bad_reminder = Reminder.objects.get(appointment=bad)
        self.assertEqual(bad_reminder.status, ReminderStatus.FAILED)
        self.assertEqual(bad_reminder.attempts, 1)
        for appointment in (first, second):
            reminder = Reminder.objects.get(appointment=appointment)
            self.assertEqual(reminder.status, ReminderStatus.SENT)
            self.assertEqual(reminder.attempts, 1)

    def test_claim_prevents_a_second_run_sending_the_same_reminder(self):
        appointment = self.make_appointment()
        seen = []

        def sender(phone, text):
            seen.append(phone)
            inner = reminders.send_due_reminders(now=DAY_BEFORE_DUE)
            self.assertEqual(inner["sent"], 0)

        with mock.patch(
            "booking.reminders.messaging.send", side_effect=sender
        ) as send:
            summary = reminders.send_due_reminders(now=DAY_BEFORE_DUE)

        self.assertEqual(send.call_count, 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(summary["sent"], 1)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.SENT)
        self.assertEqual(reminder.attempts, 1)

    def test_appointment_is_rechecked_before_sending(self):
        appointment = self.make_appointment()

        def cancel_then_build(appt):
            Appointment.objects.filter(pk=appt.pk).update(
                status=AppointmentStatus.CANCELLED
            )
            return "Would have sent"

        with mock.patch(
            "booking.reminders.build_reminder_message",
            side_effect=cancel_then_build,
        ), mock.patch("booking.reminders.messaging.send") as send:
            summary = reminders.send_due_reminders(now=DAY_BEFORE_DUE)

        self.assertEqual(send.call_count, 0)
        self.assertEqual(summary["skipped"], 1)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.PENDING)
        self.assertEqual(reminder.attempts, 0)
        self.assertIsNone(reminder.sent_at)


class ReminderMessageTests(ReminderTestCase):
    def test_message_contains_all_fields_in_lagos_time(self):
        start_utc = datetime(2030, 1, 11, 23, 30, tzinfo=ZoneInfo("UTC"))
        appointment = self.make_appointment(start_at=start_utc)
        message = reminders.build_reminder_message(appointment)
        local = start_utc.astimezone(LAGOS)
        self.assertIn("Spapal Salon", message)
        self.assertIn("Silk press", message)
        self.assertIn("Tola", message)
        self.assertIn(local.strftime("%a %d %b %Y"), message)
        self.assertIn("00:30", message)
        self.assertIn("+2348000000000", message)
        self.assertLess(len(message), 160)

    @override_settings(
        SALON_NAME="The Extraordinarily Long Spapal Hair and Beauty Palace",
        SALON_PHONE="+2348012345678",
    )
    def test_long_names_are_shortened_to_stay_under_160_characters(self):
        service = Service.objects.create(
            name="Supercalifragilistic Ultra Deep Conditioning Treatment " * 2,
            duration_minutes=60,
            price_kobo=1500000,
            deposit_kobo=0,
        )
        staff = Staff.objects.create(
            name="Chinwendu Ngozi Adaeze Okafor-Eze " * 2
        )
        appointment = self.make_appointment(service=service, staff=staff)
        message = reminders.build_reminder_message(appointment)
        self.assertLess(len(message), 160)
        self.assertIn("+2348012345678", message)
        self.assertIn("...", message)
        self.assertIn("11:00", message)


class ReminderCommandTests(ReminderTestCase):
    def test_send_reminders_command_accepts_now_and_sends_due(self):
        appointment = self.make_appointment()
        output = StringIO()
        with mock.patch("booking.reminders.messaging.send") as send:
            call_command(
                "send_reminders",
                now=DAY_BEFORE_DUE.isoformat(),
                stdout=output,
            )
        self.assertEqual(send.call_count, 1)
        self.assertIn("1 sent", output.getvalue())
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.SENT)

    def test_run_jobs_runs_process_waitlist_then_send_reminders(self):
        with mock.patch(
            "booking.management.commands.run_jobs.call_command"
        ) as call:
            call_command("run_jobs")
        names = [entry.args[0] for entry in call.call_args_list]
        self.assertEqual(names, ["process_waitlist", "send_reminders"])

    def test_run_jobs_actually_sends_due_reminders_with_now(self):
        appointment = self.make_appointment()
        output = StringIO()
        with mock.patch("booking.reminders.messaging.send") as send:
            call_command(
                "run_jobs",
                now=DAY_BEFORE_DUE.isoformat(),
                stdout=output,
            )
        self.assertEqual(send.call_count, 1)
        reminder = Reminder.objects.get(appointment=appointment)
        self.assertEqual(reminder.status, ReminderStatus.SENT)
        self.assertIn("Reminders: 1 sent", output.getvalue())
