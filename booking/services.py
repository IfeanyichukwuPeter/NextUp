import re
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Appointment, AppointmentStatus

HOLD_DURATION = timedelta(minutes=10)

BLOCKING_STATUSES = (
    AppointmentStatus.CONFIRMED,
    AppointmentStatus.COMPLETED,
    AppointmentStatus.NO_SHOW,
)

ALLOWED_TRANSITIONS = {
    AppointmentStatus.HELD: {
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.CANCELLED,
        AppointmentStatus.EXPIRED,
    },
    AppointmentStatus.CONFIRMED: {
        AppointmentStatus.CANCELLED,
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
    },
}


class BookingError(ValueError):
    """Raised when a booking rule or state transition is violated."""


def normalize_phone(raw):
    """Return a Nigerian phone number in +234XXXXXXXXXX format."""
    if not isinstance(raw, str):
        raise BookingError("Phone number must be a string.")

    value = raw.strip()
    if re.fullmatch(r"080[0-9]{8}", value):
        return "+234" + value[1:]
    if re.fullmatch(r"234[0-9]{10}", value):
        return "+" + value
    if re.fullmatch(r"\+234[0-9]{10}", value):
        return value
    raise BookingError("Phone number must be a Nigerian number (080..., 234..., or +234...).")


def _resolve_now(now):
    resolved = timezone.now() if now is None else now
    _require_aware(resolved, "now")
    return resolved


def _require_aware(value, name):
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise BookingError(f"{name} must be a timezone-aware datetime.")


def _blocking_overlap_q(staff, start_at, end_at, now):
    return (
        Q(staff=staff)
        & Q(start_at__lt=end_at, end_at__gt=start_at)
        & (
            Q(status__in=BLOCKING_STATUSES)
            | Q(status=AppointmentStatus.HELD, hold_expires_at__gt=now)
        )
    )


def is_slot_free(staff, start_at, end_at, now=None):
    """Return True when no blocking appointment overlaps [start_at, end_at)."""
    _require_aware(start_at, "start_at")
    _require_aware(end_at, "end_at")
    now = _resolve_now(now)

    if end_at <= start_at:
        return False

    return not Appointment.objects.filter(
        _blocking_overlap_q(staff, start_at, end_at, now)
    ).exists()


def create_hold(customer, staff, service, start_at, now=None):
    """Atomically check slot availability and create a 10-minute hold."""
    with transaction.atomic():
        now = _resolve_now(now)
        _require_aware(start_at, "start_at")

        if not staff.active:
            raise BookingError("Staff is inactive.")
        if not service.active:
            raise BookingError("Service is inactive.")
        if service.duration_minutes <= 0:
            raise BookingError("Service duration must be positive.")
        if start_at < now:
            raise BookingError("Start time cannot be in the past.")

        end_at = start_at + timedelta(minutes=service.duration_minutes)
        if not is_slot_free(staff, start_at, end_at, now):
            raise BookingError("Slot is not available.")

        return Appointment.objects.create(
            customer=customer,
            staff=staff,
            service=service,
            start_at=start_at,
            end_at=end_at,
            status=AppointmentStatus.HELD,
            hold_expires_at=now + HOLD_DURATION,
            deposit_kobo=service.deposit_kobo,
            created_at=now,
        )


def confirm(appointment, now=None):
    """Confirm an unexpired HELD appointment, or expire it and raise BookingError."""
    now = _resolve_now(now)
    if appointment.pk is None:
        raise BookingError("Appointment must be saved before confirming.")

    expired = False
    with transaction.atomic():
        locked = Appointment.objects.select_for_update().get(pk=appointment.pk)
        allowed = ALLOWED_TRANSITIONS.get(locked.status, set())
        if AppointmentStatus.CONFIRMED not in allowed:
            raise BookingError(f"Cannot confirm an appointment in {locked.status} status.")

        if locked.hold_expires_at is None or now >= locked.hold_expires_at:
            locked.status = AppointmentStatus.EXPIRED
            locked.save(update_fields=["status"])
            expired = True
        else:
            locked.status = AppointmentStatus.CONFIRMED
            locked.save(update_fields=["status"])

    # Update the caller's instance after the transaction has committed, so the
    # EXPIRED status is never rolled back by the BookingError raised below.
    appointment.status = locked.status
    if expired:
        raise BookingError("Hold has expired.")
    return appointment


def cancel(appointment, now=None):
    return _transition(appointment, AppointmentStatus.CANCELLED, now)


def complete(appointment, now=None):
    return _transition(appointment, AppointmentStatus.COMPLETED, now)


def mark_no_show(appointment, now=None):
    return _transition(appointment, AppointmentStatus.NO_SHOW, now)


def _transition(appointment, target_status, now):
    now = _resolve_now(now)
    if appointment.pk is None:
        raise BookingError("Appointment must be saved to change its status.")

    with transaction.atomic():
        locked = Appointment.objects.select_for_update().get(pk=appointment.pk)
        allowed = ALLOWED_TRANSITIONS.get(locked.status, set())
        if target_status not in allowed:
            raise BookingError(
                f"Cannot transition from {locked.status} to {target_status}."
            )

        if target_status in {AppointmentStatus.COMPLETED, AppointmentStatus.NO_SHOW}:
            if now < locked.start_at:
                raise BookingError(
                    f"Cannot mark appointment as {target_status} before its start time."
                )

        locked.status = target_status
        locked.save(update_fields=["status"])

    appointment.status = target_status
    return appointment
