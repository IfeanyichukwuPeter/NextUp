import re
from datetime import date as date_type
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Staff,
)


def _hold_duration():
    return timedelta(minutes=int(settings.HOLD_MINUTES))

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
    raise BookingError(
        "Phone number must be a Nigerian number (080..., 234..., or +234...)."
    )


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
    """Atomically check slot availability and create a hold."""
    with transaction.atomic():
        now = _resolve_now(now)
        _require_aware(start_at, "start_at")

        # Serialize all slot checks and writes for this staff member. On
        # Postgres this is a row lock; on SQLite transactions are already
        # IMMEDIATE so the lock is a no-op but writes still serialize.
        locked_staff = Staff.objects.select_for_update().get(pk=staff.pk)

        if not locked_staff.active:
            raise BookingError("Staff is inactive.")
        if not service.active:
            raise BookingError("Service is inactive.")
        if service.duration_minutes <= 0:
            raise BookingError("Service duration must be positive.")
        if start_at < now:
            raise BookingError("Start time cannot be in the past.")

        end_at = start_at + timedelta(minutes=service.duration_minutes)
        if not is_slot_free(locked_staff, start_at, end_at, now):
            raise BookingError("Slot is not available.")

        return Appointment.objects.create(
            customer=customer,
            staff=locked_staff,
            service=service,
            start_at=start_at,
            end_at=end_at,
            status=AppointmentStatus.HELD,
            hold_expires_at=now + _hold_duration(),
            deposit_kobo=service.deposit_kobo,
            created_at=now,
        )


def _as_time_setting(value):
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return time.fromisoformat(value)
        except ValueError as exc:
            raise BookingError("Invalid booking hours setting.") from exc
    if isinstance(value, int) and not isinstance(value, bool):
        return time(value, 0)
    raise BookingError("Invalid booking hours setting.")


def available_slots(staff, service, date, now=None):
    """Return aware, bookable start times on a 30-minute grid for a local date."""
    now = _resolve_now(now)
    if isinstance(date, datetime) or not isinstance(date, date_type):
        raise BookingError("date must be a date.")
    if not staff.active or not service.active or service.duration_minutes <= 0:
        return []

    open_time = _as_time_setting(settings.BOOKING_OPEN_TIME)
    close_time = _as_time_setting(settings.BOOKING_CLOSE_TIME)
    step_minutes = int(settings.BOOKING_SLOT_MINUTES)
    if step_minutes <= 0 or close_time <= open_time:
        return []

    tz = timezone.get_current_timezone()
    open_at = timezone.make_aware(datetime.combine(date, open_time), tz)
    close_at = timezone.make_aware(datetime.combine(date, close_time), tz)
    duration = timedelta(minutes=service.duration_minutes)
    step = timedelta(minutes=step_minutes)

    slots = []
    start_at = open_at
    while start_at + duration <= close_at:
        end_at = start_at + duration
        if start_at >= now and is_slot_free(staff, start_at, end_at, now):
            slots.append(start_at)
        start_at += step
    return slots


def book_confirmed(name, phone, staff, service, start_at, now=None):
    """Book a confirmed appointment, creating or reusing the customer atomically."""
    with transaction.atomic():
        now = _resolve_now(now)
        cleaned_name = name.strip() if isinstance(name, str) else ""
        if not cleaned_name:
            raise BookingError("Customer name is required.")
        normalized_phone = normalize_phone(phone)

        customer, _created = Customer.objects.get_or_create(
            phone=normalized_phone,
            defaults={"name": cleaned_name},
        )
        hold = create_hold(customer, staff, service, start_at, now)
        return confirm(hold, now)


def book_appointment(
    name,
    phone,
    staff,
    service,
    start_at,
    payment_method=PaymentMethod.ONLINE,
    now=None,
):
    """Book an appointment, taking a deposit online or in cash when required.

    Returns ``(appointment, payment)``. A zero-deposit booking is confirmed
    immediately and has no Payment.
    """
    with transaction.atomic():
        now = _resolve_now(now)
        cleaned_name = name.strip() if isinstance(name, str) else ""
        if not cleaned_name:
            raise BookingError("Customer name is required.")
        normalized_phone = normalize_phone(phone)

        method = (payment_method or PaymentMethod.ONLINE)
        if isinstance(method, str):
            method = method.strip().upper()
        if method not in {PaymentMethod.ONLINE, PaymentMethod.CASH}:
            raise BookingError("Unknown payment method.")

        customer, _created = Customer.objects.get_or_create(
            phone=normalized_phone,
            defaults={"name": cleaned_name},
        )
        hold = create_hold(customer, staff, service, start_at, now)

        if hold.deposit_kobo == 0:
            return confirm(hold, now), None

        if method == PaymentMethod.CASH:
            confirm(hold, now)
            payment = Payment.objects.create(
                appointment=hold,
                amount_kobo=hold.deposit_kobo,
                method=PaymentMethod.CASH,
                status=PaymentStatus.PAID,
                created_at=now,
                paid_at=now,
            )
            return hold, payment

        payment = Payment.objects.create(
            appointment=hold,
            amount_kobo=hold.deposit_kobo,
            method=PaymentMethod.ONLINE,
            status=PaymentStatus.PENDING,
            created_at=now,
        )
        return hold, payment


def mark_paid(reference, amount_kobo, now=None):
    """Mark an online payment as paid and confirm, expire, or flag for refund."""
    with transaction.atomic():
        now = _resolve_now(now)
        payment_preview = (
            Payment.objects.select_related("appointment")
            .filter(reference=reference)
            .first()
        )
        if payment_preview is None:
            raise BookingError("Payment not found.")

        # Lock the Staff row before checking/claiming the slot so a payment
        # cannot race with a new hold or waitlist offer for the same time.
        Staff.objects.select_for_update().get(
            pk=payment_preview.appointment.staff_id
        )
        payment = Payment.objects.select_for_update().get(
            pk=payment_preview.pk
        )
        if amount_kobo != payment.amount_kobo:
            raise BookingError("Payment amount does not match.")

        if payment.status in {
            PaymentStatus.PAID,
            PaymentStatus.NEEDS_REFUND,
            PaymentStatus.REFUNDED,
        }:
            return payment

        appointment = Appointment.objects.select_for_update().get(
            pk=payment.appointment_id
        )
        hold_expired = appointment.status == AppointmentStatus.EXPIRED or (
            appointment.status == AppointmentStatus.HELD
            and (
                appointment.hold_expires_at is None
                or now >= appointment.hold_expires_at
            )
        )

        can_confirm = False
        if appointment.status == AppointmentStatus.HELD and not hold_expired:
            can_confirm = appointment.start_at >= now
        elif appointment.status in {
            AppointmentStatus.HELD,
            AppointmentStatus.EXPIRED,
        }:
            can_confirm = (
                appointment.start_at >= now
                and is_slot_free(
                    appointment.staff_id,
                    appointment.start_at,
                    appointment.end_at,
                    now,
                )
            )

        if can_confirm:
            payment.status = PaymentStatus.PAID
            payment.paid_at = now
            payment.save(update_fields=["status", "paid_at"])
            # This is the only place an EXPIRED appointment may be confirmed.
            appointment.status = AppointmentStatus.CONFIRMED
            appointment.save(update_fields=["status"])
            from . import waitlist

            waitlist.mark_booked_for_appointment(appointment)
        else:
            payment.status = PaymentStatus.NEEDS_REFUND
            payment.paid_at = None
            payment.save(update_fields=["status", "paid_at"])
        return payment


def mark_refunded(payment, now=None):
    """Mark a refundable payment as refunded."""
    now = _resolve_now(now)
    if payment.pk is None:
        raise BookingError("Payment must be saved before refunding.")

    with transaction.atomic():
        locked = (
            Payment.objects.select_for_update()
            .select_related("appointment")
            .get(pk=payment.pk)
        )
        can_refund = locked.status == PaymentStatus.NEEDS_REFUND or (
            locked.status == PaymentStatus.PAID
            and locked.appointment.status == AppointmentStatus.CANCELLED
        )
        if not can_refund:
            raise BookingError("Cannot mark this payment as refunded.")
        locked.status = PaymentStatus.REFUNDED
        locked.refunded_at = now
        locked.save(update_fields=["status", "refunded_at"])

    payment.status = locked.status
    payment.refunded_at = locked.refunded_at
    return payment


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
            from . import waitlist

            waitlist.mark_booked_for_appointment(locked)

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
    if target_status == AppointmentStatus.CANCELLED:
        from . import waitlist

        waitlist.appointment_cancelled(locked, now)
    return appointment
