"""Fake payment provider helpers.

No real Paystack calls are made yet. These helpers centralise payment URLs and
state decisions so a real provider can replace them later.
"""

from django.conf import settings
from django.urls import reverse


def pay_path(reference):
    return reverse("pay", kwargs={"reference": reference})


def fake_pay_path(reference):
    return reverse("pay_fake", kwargs={"reference": reference})


def payment_link_url(request, reference):
    return request.build_absolute_uri(pay_path(reference))


def fake_payments_enabled():
    return bool(getattr(settings, "FAKE_PAYMENTS_ENABLED", False))


def payment_expires_at(payment):
    return payment.appointment.hold_expires_at


def pay_state(payment, now):
    """Return the public pay-page state for a payment."""
    if payment.status == payment.Status.PAID:
        return "paid"
    if payment.status == payment.Status.NEEDS_REFUND:
        return "needs_refund"

    appointment = payment.appointment
    expires_at = appointment.hold_expires_at
    if (
        appointment.status != appointment.Status.HELD
        or expires_at is None
        or now >= expires_at
        or now > appointment.start_at
    ):
        return "expired"
    return "payable"


def complete_fake_payment(payment, now):
    """Complete a fake provider payment via the payment service."""
    from .services import mark_paid

    return mark_paid(payment.reference, payment.amount_kobo, now)
