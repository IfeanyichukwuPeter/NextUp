"""Appointment reminders sent through the console messaging sender."""

import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import messaging
from .models import (
    Appointment,
    AppointmentStatus,
    Reminder,
    ReminderKind,
    ReminderStatus,
)

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
MAX_MESSAGE_LENGTH = 159  # Strictly under 160 characters.
LAGOS = ZoneInfo("Africa/Lagos")


def _resolve_now(now):
    return timezone.now() if now is None else now


def _due_reminder_for(appointment, now):
    """Return (kind, due_at) when a reminder is due, otherwise None."""
    start_at = appointment.start_at
    if appointment.status != AppointmentStatus.CONFIRMED or start_at <= now:
        return None

    day_before_due = start_at - timedelta(hours=24)
    two_hours_due = start_at - timedelta(hours=2)

    if day_before_due <= now < two_hours_due:
        kind, due_at = ReminderKind.DAY_BEFORE, day_before_due
    elif two_hours_due <= now < start_at:
        kind, due_at = ReminderKind.TWO_HOURS, two_hours_due
    else:
        return None

    # A booking made after the reminder's due time skips that reminder.
    if appointment.created_at > due_at:
        return None
    return kind, due_at


def _clean_name(value):
    return " ".join(str(value or "").split())


def _shorten_name(value, limit):
    value = _clean_name(value)
    if len(value) <= limit:
        return value
    if limit <= 3:
        return value[: max(0, limit)]
    return value[: limit - 3].rstrip() + "..."


def _compose_message(salon, service, staff, day, time_text, phone):
    return (
        f"{salon} reminder: {service} with {staff} "
        f"on {day} at {time_text}. Call {phone}."
    )


def build_reminder_message(appointment):
    """Build a Lagos-local reminder message that is strictly under 160 chars."""
    salon_name = settings.SALON_NAME
    salon_phone = settings.SALON_PHONE
    local_start = timezone.localtime(appointment.start_at, LAGOS)
    day = local_start.strftime("%a %d %b %Y")
    time_text = local_start.strftime("%H:%M")

    salon = _clean_name(salon_name)
    service = _clean_name(appointment.service.name)
    staff = _clean_name(appointment.staff.name)

    message = _compose_message(
        salon, service, staff, day, time_text, salon_phone
    )
    if len(message) <= MAX_MESSAGE_LENGTH:
        return message

    fixed_length = len(
        _compose_message("", "", "", day, time_text, salon_phone)
    )
    budget = max(0, MAX_MESSAGE_LENGTH - fixed_length)
    share = max(1, budget // 3)
    salon = _shorten_name(salon, share)
    service = _shorten_name(service, share)
    staff = _shorten_name(staff, share)
    message = _compose_message(
        salon, service, staff, day, time_text, salon_phone
    )
    # If an unusually long fixed field (for example a very long phone number)
    # overflows, keep the guarantee and trim from the end.
    return message[:MAX_MESSAGE_LENGTH]


# Friendly aliases for callers and tests.
format_reminder_message = build_reminder_message


def _claim_reminder(reminder, now):
    """Atomically claim a due reminder before sending outside the transaction."""
    with transaction.atomic():
        locked = Reminder.objects.select_for_update().get(pk=reminder.pk)
        if locked.status == ReminderStatus.SENT:
            return None
        if locked.attempts >= MAX_ATTEMPTS:
            return None
        if locked.status not in {
            ReminderStatus.PENDING,
            ReminderStatus.FAILED,
        }:
            return None

        previous_status = locked.status
        previous_attempts = locked.attempts
        # Reserve the row as SENT while the send is in flight so another run
        # cannot pick it up concurrently. A failure changes it to FAILED.
        locked.status = ReminderStatus.SENT
        locked.sent_at = now
        locked.attempts += 1
        locked.save(update_fields=["status", "sent_at", "attempts"])
        return locked.pk, previous_status, previous_attempts


def _release_claim(claim, now):
    reminder_id, previous_status, previous_attempts = claim
    Reminder.objects.filter(
        pk=reminder_id,
        status=ReminderStatus.SENT,
        sent_at=now,
    ).update(
        status=previous_status,
        attempts=previous_attempts,
        sent_at=None,
    )


def send_due_reminders(now=None):
    """Send all reminders due at ``now``, returning a small summary dict."""
    now = _resolve_now(now)
    summary = {"sent": 0, "failed": 0, "skipped": 0}
    attempted_reminders = set()

    candidates = list(
        Appointment.objects.filter(
            status=AppointmentStatus.CONFIRMED,
            start_at__gt=now,
            start_at__lte=now + timedelta(hours=24),
        )
        .select_related("customer", "service", "staff")
        .order_by("start_at", "pk")
    )

    for appointment in candidates:
        due = _due_reminder_for(appointment, now)
        if due is None:
            continue
        kind, _due_at = due

        reminder, _created = Reminder.objects.get_or_create(
            appointment=appointment,
            kind=kind,
        )
        if reminder.pk in attempted_reminders:
            continue
        attempted_reminders.add(reminder.pk)

        claim = _claim_reminder(reminder, now)
        if claim is None:
            summary["skipped"] += 1
            continue

        try:
            fresh = (
                Appointment.objects.select_related(
                    "customer", "service", "staff"
                )
                .filter(pk=appointment.pk)
                .first()
            )
            if (
                fresh is None
                or fresh.status != AppointmentStatus.CONFIRMED
                or fresh.start_at <= now
            ):
                _release_claim(claim, now)
                summary["skipped"] += 1
                continue

            message = build_reminder_message(fresh)

            # Re-check right before sending in case the appointment changed
            # while the message was being prepared.
            still_confirmed = Appointment.objects.filter(
                pk=fresh.pk,
                status=AppointmentStatus.CONFIRMED,
                start_at__gt=now,
            ).exists()
            if not still_confirmed:
                _release_claim(claim, now)
                summary["skipped"] += 1
                continue

            messaging.send(fresh.customer.phone, message)
        except Exception:
            logger.exception(
                "Failed to send %s reminder to appointment %s",
                kind,
                appointment.pk,
            )
            Reminder.objects.filter(pk=claim[0]).update(
                status=ReminderStatus.FAILED,
                sent_at=None,
            )
            summary["failed"] += 1
        else:
            summary["sent"] += 1

    return summary


# Convenient alias with the same name as the management command.
send_reminders = send_due_reminders
