"""Waitlist offers and slot backfilling.

When an appointment is cancelled, the freed slot is offered to the oldest
waiting customer whose service fits. An offer creates a short-lived HELD
appointment (and a pending deposit payment when required) so the slot is
reserved while the customer decides.
"""

import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from . import messaging
from .models import (
    Appointment,
    AppointmentStatus,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Staff,
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
    generate_waitlist_token,
)
from .services import BookingError, confirm, is_slot_free

logger = logging.getLogger(__name__)

OFFER_MINUTES = getattr(settings, "OFFER_MINUTES", 15)
MINIMUM_NOTICE_MINUTES = getattr(
    settings, "WAITLIST_MINIMUM_NOTICE_MINUTES", 30
)


def _resolve_now(now):
    resolved = timezone.now() if now is None else now
    if timezone.is_naive(resolved):
        raise BookingError("now must be a timezone-aware datetime.")
    return resolved


def _lock_staff(staff_or_pk):
    staff_pk = staff_or_pk if isinstance(staff_or_pk, int) else staff_or_pk.pk
    return Staff.objects.select_for_update().get(pk=staff_pk)


def _offer_duration():
    return timedelta(
        minutes=int(getattr(settings, "OFFER_MINUTES", OFFER_MINUTES))
    )


def _minimum_notice():
    return timedelta(
        minutes=int(
            getattr(
                settings,
                "WAITLIST_MINIMUM_NOTICE_MINUTES",
                MINIMUM_NOTICE_MINUTES,
            )
        )
    )


def _as_time_setting(value):
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        return time.fromisoformat(value)
    return time(int(value), 0)


def _service_fits(staff, service, start_at, now):
    """Return the appointment end time if the whole service fits and is free."""
    if not staff.active or not service.active or service.duration_minutes <= 0:
        return None

    tz = timezone.get_current_timezone()
    local_start = timezone.localtime(start_at)
    day = local_start.date()
    close_at = timezone.make_aware(
        datetime.combine(day, _as_time_setting(settings.BOOKING_CLOSE_TIME)),
        tz,
    )
    end_at = start_at + timedelta(minutes=service.duration_minutes)
    if end_at > close_at:
        return None
    if not is_slot_free(staff, start_at, end_at, now):
        return None
    return end_at


def _deliver(phone, text):
    try:
        messaging.send(phone, text)
    except Exception:  # A messaging failure must never undo a booking change.
        logger.exception("Failed to send message to %s", phone)


def _notify_offer(entry, offer):
    """Queue the offer message for delivery after the transaction commits."""
    phone = entry.customer.phone
    offer_path = reverse("waitlist_offer", kwargs={"token": offer.token})
    local_start = timezone.localtime(offer.start_at)
    local_expires = timezone.localtime(offer.expires_at)
    text = (
        f"Spapal: a slot is available for {entry.service.name} on "
        f"{local_start:%a %d %b at %H:%M}. Claim it here: {offer_path} "
        f"before {local_expires:%H:%M}."
    )
    transaction.on_commit(lambda: _deliver(phone, text))


def offer_slot(staff, start_at, now=None):
    """Offer a freed slot to the oldest matching waiting entry.

    Matching entries are WAITING on the same local date, for the same staff
    member or for anyone. Entries whose service does not fit before closing
    or does not fit in the free gap are skipped. Returns the new offer or None.
    """
    now = _resolve_now(now)
    if timezone.is_naive(start_at):
        raise BookingError("start_at must be a timezone-aware datetime.")
    if start_at - now < _minimum_notice():
        return None

    staff_pk = staff if isinstance(staff, int) else staff.pk
    day = timezone.localtime(start_at).date()
    with transaction.atomic():
        # Lock the staff row before checking the slot and writing an offer.
        staff = _lock_staff(staff_pk)
        already_offered = WaitlistOffer.objects.filter(
            staff=staff, start_at=start_at
        ).values_list("entry_id", flat=True)
        entries = (
            WaitlistEntry.objects.select_for_update()
            .select_related("customer", "service", "staff")
            .filter(
                status=WaitlistEntryStatus.WAITING,
                date=day,
            )
            .filter(Q(staff=staff) | Q(staff__isnull=True))
            .exclude(pk__in=already_offered)
            .order_by("created_at", "pk")
        )

        for entry in entries:
            end_at = _service_fits(
                staff, entry.service, start_at, now
            )
            if end_at is None:
                continue

            expires_at = now + _offer_duration()
            appointment = Appointment.objects.create(
                customer=entry.customer,
                staff=staff,
                service=entry.service,
                start_at=start_at,
                end_at=end_at,
                status=AppointmentStatus.HELD,
                hold_expires_at=expires_at,
                deposit_kobo=entry.service.deposit_kobo,
                created_at=now,
            )
            if entry.service.deposit_kobo > 0:
                Payment.objects.create(
                    appointment=appointment,
                    amount_kobo=entry.service.deposit_kobo,
                    method=PaymentMethod.ONLINE,
                    status=PaymentStatus.PENDING,
                    created_at=now,
                )
            offer = WaitlistOffer.objects.create(
                entry=entry,
                appointment=appointment,
                token=generate_waitlist_token(),
                staff=staff,
                start_at=start_at,
                expires_at=expires_at,
            )
            entry.status = WaitlistEntryStatus.OFFERED
            entry.save(update_fields=["status"])
            _notify_offer(entry, offer)
            return offer

    return None


def _close_offer(offer, now, appointment_status):
    """Close an offer's appointment, release the entry, and offer next."""
    appointment = Appointment.objects.select_for_update().get(
        pk=offer.appointment_id
    )
    entry = WaitlistEntry.objects.select_for_update().get(pk=offer.entry_id)
    if appointment.status == AppointmentStatus.HELD:
        appointment.status = appointment_status
        appointment.save(update_fields=["status"])
    if entry.status == WaitlistEntryStatus.OFFERED:
        entry.status = WaitlistEntryStatus.WAITING
        entry.save(update_fields=["status"])
    offer_slot(offer.staff, offer.start_at, now)


def expire_offer(offer, now=None):
    """Expire an offer that was not claimed in time."""
    now = _resolve_now(now)
    with transaction.atomic():
        preview = WaitlistOffer.objects.only("pk", "staff_id").get(pk=offer.pk)
        _lock_staff(preview.staff_id)
        locked = (
            WaitlistOffer.objects.select_for_update()
            .select_related("appointment", "entry", "staff")
            .get(pk=offer.pk)
        )
        if locked.appointment.status != AppointmentStatus.HELD:
            return None
        if locked.expires_at > now:
            return None
        _close_offer(locked, now, AppointmentStatus.EXPIRED)
        return locked


def claim_offer(offer_or_token, now=None):
    """Claim an offer.

    Returns ``(appointment, payment)``. For a deposit booking the payment is
    the pending online payment and the appointment stays HELD until it is
    paid. With no deposit the appointment is confirmed immediately.
    """
    now = _resolve_now(now)
    with transaction.atomic():
        if isinstance(offer_or_token, WaitlistOffer):
            preview = WaitlistOffer.objects.only("pk", "staff_id").get(
                pk=offer_or_token.pk
            )
        else:
            preview = WaitlistOffer.objects.only("pk", "staff_id").get(
                token=offer_or_token
            )
        _lock_staff(preview.staff_id)
        query = WaitlistOffer.objects.select_for_update().select_related(
            "appointment", "entry", "staff"
        )
        offer = query.get(pk=preview.pk)

        appointment = Appointment.objects.select_for_update().get(
            pk=offer.appointment_id
        )
        entry = WaitlistEntry.objects.select_for_update().get(
            pk=offer.entry_id
        )

        if appointment.status in {
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        }:
            if entry.status != WaitlistEntryStatus.BOOKED:
                entry.status = WaitlistEntryStatus.BOOKED
                entry.save(update_fields=["status"])
            return appointment, None

        if appointment.status != AppointmentStatus.HELD:
            raise BookingError("This offer is no longer available.")

        hold_expires_at = appointment.hold_expires_at
        active = now < offer.expires_at and (
            hold_expires_at is None or now < hold_expires_at
        )
        if not active:
            _close_offer(offer, now, AppointmentStatus.EXPIRED)
        else:
            if appointment.deposit_kobo > 0:
                payment = (
                    appointment.payments.filter(
                        status=PaymentStatus.PENDING
                    )
                    .order_by("created_at", "pk")
                    .first()
                )
                if payment is not None:
                    return appointment, payment

            confirmed = confirm(appointment, now)
            entry.status = WaitlistEntryStatus.BOOKED
            entry.save(update_fields=["status"])
            return confirmed, None

    # Raise only after the transaction commits the expiry and next offer.
    raise BookingError("This offer has expired.")


def decline_offer(offer_or_token, now=None):
    """Decline an active offer and pass the slot to the next waiting entry."""
    now = _resolve_now(now)
    expired = False
    with transaction.atomic():
        if isinstance(offer_or_token, WaitlistOffer):
            preview = WaitlistOffer.objects.only("pk", "staff_id").get(
                pk=offer_or_token.pk
            )
        else:
            preview = WaitlistOffer.objects.only("pk", "staff_id").get(
                token=offer_or_token
            )
        _lock_staff(preview.staff_id)
        query = WaitlistOffer.objects.select_for_update().select_related(
            "appointment", "entry", "staff"
        )
        offer = query.get(pk=preview.pk)

        if offer.appointment.status == AppointmentStatus.CANCELLED:
            return offer
        if offer.appointment.status != AppointmentStatus.HELD:
            raise BookingError("This offer is no longer active.")
        if now >= offer.expires_at:
            _close_offer(offer, now, AppointmentStatus.EXPIRED)
            expired = True
        else:
            _close_offer(offer, now, AppointmentStatus.CANCELLED)

    if expired:
        raise BookingError("This offer has expired.")
    return offer


def remove_entry(entry, now=None):
    """Remove a waitlist entry, releasing any active offer."""
    now = _resolve_now(now)
    with transaction.atomic():
        offer_preview = (
            WaitlistOffer.objects.filter(
                entry_id=entry.pk,
                appointment__status=AppointmentStatus.HELD,
            )
            .order_by("-pk")
            .values("staff_id")
            .first()
        )
        if offer_preview is not None:
            _lock_staff(offer_preview["staff_id"])
        locked = WaitlistEntry.objects.select_for_update().get(pk=entry.pk)
        locked.status = WaitlistEntryStatus.REMOVED
        locked.save(update_fields=["status"])

        offer = (
            WaitlistOffer.objects.select_for_update()
            .select_related("appointment", "staff")
            .filter(
                entry=locked,
                appointment__status=AppointmentStatus.HELD,
            )
            .order_by("-pk")
            .first()
        )
        if offer is not None:
            _close_offer(offer, now, AppointmentStatus.CANCELLED)
        return locked


def mark_booked_for_appointment(appointment):
    """Mark the waitlist entry behind an appointment as BOOKED."""
    offer = (
        WaitlistOffer.objects.select_related("entry")
        .filter(appointment=appointment)
        .first()
    )
    if offer is None:
        return
    entry = offer.entry
    if entry.status in {
        WaitlistEntryStatus.WAITING,
        WaitlistEntryStatus.OFFERED,
    }:
        entry.status = WaitlistEntryStatus.BOOKED
        entry.save(update_fields=["status"])


def appointment_cancelled(appointment, now=None):
    """React to a cancelled appointment: return its entry and offer the slot."""
    now = _resolve_now(now)
    with transaction.atomic():
        _lock_staff(appointment.staff_id)
        offer = (
            WaitlistOffer.objects.select_related("entry")
            .filter(appointment=appointment)
            .first()
        )
        if offer is not None and offer.entry.status == WaitlistEntryStatus.OFFERED:
            entry = WaitlistEntry.objects.select_for_update().get(
                pk=offer.entry_id
            )
            if entry.status == WaitlistEntryStatus.OFFERED:
                entry.status = WaitlistEntryStatus.WAITING
                entry.save(update_fields=["status"])
        offer_slot(appointment.staff, appointment.start_at, now)


def process_expired(now=None):
    """Expire stale offers and unpaid holds, then offer freed slots onward."""
    now = _resolve_now(now)
    expired_offers = 0
    expired_holds = 0

    with transaction.atomic():
        processed_appointments = set()

        offer_candidates = list(
            WaitlistOffer.objects.filter(
                expires_at__lte=now,
                appointment__status=AppointmentStatus.HELD,
            ).order_by("expires_at", "pk")
        )
        hold_candidates = list(
            Appointment.objects.filter(
                status=AppointmentStatus.HELD,
                hold_expires_at__lte=now,
            ).order_by("hold_expires_at", "pk")
        )

        # Lock all involved staff rows first, in a stable order, before
        # claiming offers or holds. This serializes competing job runs.
        staff_ids = {offer.staff_id for offer in offer_candidates}
        staff_ids.update(
            appointment.staff_id for appointment in hold_candidates
        )
        if hold_candidates:
            staff_ids.update(
                WaitlistOffer.objects.filter(
                    appointment_id__in=[
                        appointment.pk for appointment in hold_candidates
                    ]
                ).values_list("staff_id", flat=True)
            )
        if staff_ids:
            list(
                Staff.objects.select_for_update()
                .filter(pk__in=staff_ids)
                .order_by("pk")
            )

        for candidate in offer_candidates:
            # Claim the offer row and re-check it after any competing run.
            offer = (
                WaitlistOffer.objects.select_for_update()
                .select_related("appointment", "entry", "staff")
                .filter(
                    pk=candidate.pk,
                    expires_at__lte=now,
                    appointment__status=AppointmentStatus.HELD,
                )
                .first()
            )
            if offer is None:
                continue
            appointment = Appointment.objects.select_for_update().get(
                pk=offer.appointment_id
            )
            if appointment.status != AppointmentStatus.HELD:
                continue
            appointment.status = AppointmentStatus.EXPIRED
            appointment.save(update_fields=["status"])
            processed_appointments.add(appointment.pk)
            entry = WaitlistEntry.objects.select_for_update().get(
                pk=offer.entry_id
            )
            if entry.status == WaitlistEntryStatus.OFFERED:
                entry.status = WaitlistEntryStatus.WAITING
                entry.save(update_fields=["status"])
            expired_offers += 1
            offer_slot(offer.staff, offer.start_at, now)

        holds = list(
            Appointment.objects.filter(
                status=AppointmentStatus.HELD,
                hold_expires_at__lte=now,
            )
            .exclude(pk__in=processed_appointments)
            .order_by("hold_expires_at", "pk")
        )
        for appointment in holds:
            locked = (
                Appointment.objects.select_for_update()
                .filter(
                    pk=appointment.pk,
                    status=AppointmentStatus.HELD,
                    hold_expires_at__lte=now,
                )
                .first()
            )
            if locked is None:
                continue
            if locked.pk in processed_appointments:
                continue
            locked.status = AppointmentStatus.EXPIRED
            locked.save(update_fields=["status"])
            processed_appointments.add(locked.pk)
            expired_holds += 1

            offer = (
                WaitlistOffer.objects.select_for_update()
                .select_related("entry", "staff")
                .filter(appointment=locked)
                .first()
            )
            if offer is not None:
                entry = WaitlistEntry.objects.select_for_update().get(
                    pk=offer.entry_id
                )
                if entry.status == WaitlistEntryStatus.OFFERED:
                    entry.status = WaitlistEntryStatus.WAITING
                    entry.save(update_fields=["status"])
                offer_slot(offer.staff, offer.start_at, now)

    return {"expired_offers": expired_offers, "expired_holds": expired_holds}


def offer_state(offer, now=None):
    """Return the public state of an offer for the offer page."""
    now = _resolve_now(now)
    appointment = offer.appointment
    if appointment.status in {
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.COMPLETED,
        AppointmentStatus.NO_SHOW,
    }:
        return "booked"
    if appointment.status == AppointmentStatus.CANCELLED:
        return "declined"
    if appointment.status == AppointmentStatus.EXPIRED:
        return "expired"
    hold_expires_at = appointment.hold_expires_at
    if now >= offer.expires_at or (
        hold_expires_at is not None and now >= hold_expires_at
    ):
        return "expired"
    return "active"
