"""Demo data seeding and refresh helpers."""

from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import (
    Appointment,
    AppointmentStatus,
    Customer,
    DemoState,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Reminder,
    Service,
    Staff,
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
)

DEMO_USERNAME = "demo"
DEMO_PASSWORD = "demo12345"
DEMO_IDLE_TIMEOUT = timedelta(minutes=10)


def _aware(day, hour, minute=0):
    tz = timezone.get_current_timezone()
    return timezone.make_aware(datetime.combine(day, datetime.min.time()).replace(
        hour=hour, minute=minute
    ), tz)


def _ensure_demo_user():
    User = get_user_model()
    user, created = User.objects.get_or_create(
        username=DEMO_USERNAME,
        defaults={"email": "demo@example.com"},
    )
    update_fields = []
    if created or not user.check_password(DEMO_PASSWORD):
        user.set_password(DEMO_PASSWORD)
        update_fields.append("password")
    if user.is_staff:
        user.is_staff = False
        update_fields.append("is_staff")
    if user.is_superuser:
        user.is_superuser = False
        update_fields.append("is_superuser")
    if not user.is_active:
        user.is_active = True
        update_fields.append("is_active")
    if update_fields:
        user.save(update_fields=update_fields)
    return user


def seed_demo(reset=False, now=None):
    """Create a coherent demo dataset. With ``reset`` all booking data is wiped."""
    now = timezone.now() if now is None else now
    today = timezone.localdate(now)
    tomorrow = today + timedelta(days=1)

    with transaction.atomic():
        if reset:
            # Delete in dependency order so PROTECT foreign keys are respected.
            Reminder.objects.all().delete()
            Payment.objects.all().delete()
            WaitlistOffer.objects.all().delete()
            Appointment.objects.all().delete()
            WaitlistEntry.objects.all().delete()
            Customer.objects.all().delete()
            Service.objects.all().delete()
            Staff.objects.all().delete()

        staff_one, _ = Staff.objects.get_or_create(
            name="Tola", defaults={"active": True}
        )
        staff_two, _ = Staff.objects.get_or_create(
            name="Kemi", defaults={"active": True}
        )
        silk, _ = Service.objects.get_or_create(
            name="Demo silk press",
            defaults={
                "duration_minutes": 60,
                "price_kobo": 1500000,
                "deposit_kobo": 500000,
                "active": True,
            },
        )
        braids, _ = Service.objects.get_or_create(
            name="Demo braids",
            defaults={
                "duration_minutes": 120,
                "price_kobo": 2500000,
                "deposit_kobo": 500000,
                "active": True,
            },
        )
        trim, _ = Service.objects.get_or_create(
            name="Demo quick trim",
            defaults={
                "duration_minutes": 30,
                "price_kobo": 500000,
                "deposit_kobo": 0,
                "active": True,
            },
        )

        customers = []
        for index, name in enumerate(
            ("Demo Ada", "Demo Bola", "Demo Chidi", "Demo Dayo"), start=1
        ):
            customer, _ = Customer.objects.get_or_create(
                phone=f"0809000000{index}",
                defaults={"name": name},
            )
            customers.append(customer)

        def add_appointment(customer, staff, service, day, hour, minute=0, status=AppointmentStatus.CONFIRMED, payment_status=None):
            start_at = _aware(day, hour, minute)
            appointment = Appointment.objects.create(
                customer=customer,
                staff=staff,
                service=service,
                start_at=start_at,
                end_at=start_at + timedelta(minutes=service.duration_minutes),
                status=status,
                hold_expires_at=(
                    now + timedelta(minutes=30)
                    if status == AppointmentStatus.HELD
                    else None
                ),
                deposit_kobo=service.deposit_kobo,
                created_at=now,
            )
            if payment_status is not None and service.deposit_kobo > 0:
                Payment.objects.create(
                    appointment=appointment,
                    amount_kobo=service.deposit_kobo,
                    method=PaymentMethod.ONLINE,
                    status=payment_status,
                    created_at=now,
                    paid_at=now if payment_status == PaymentStatus.PAID else None,
                )
            elif status == AppointmentStatus.HELD and service.deposit_kobo > 0:
                Payment.objects.create(
                    appointment=appointment,
                    amount_kobo=service.deposit_kobo,
                    method=PaymentMethod.ONLINE,
                    status=PaymentStatus.PENDING,
                    created_at=now,
                )
            return appointment

        # Today and tomorrow appointments, including one live hold.
        add_appointment(
            customers[0], staff_one, silk, today, 10, 0,
            payment_status=PaymentStatus.PAID,
        )
        add_appointment(
            customers[1], staff_two, braids, today, 14, 0,
            payment_status=PaymentStatus.PAID,
        )
        add_appointment(
            customers[2], staff_one, trim, tomorrow, 11, 0,
        )
        add_appointment(
            customers[3], staff_two, silk, tomorrow, 15, 0,
            status=AppointmentStatus.HELD,
        )

        # A small waiting list, mixed staff preference and "anyone".
        WaitlistEntry.objects.create(
            customer=customers[0],
            service=trim,
            staff=None,
            date=tomorrow,
            status=WaitlistEntryStatus.WAITING,
            created_at=now - timedelta(hours=2),
        )
        WaitlistEntry.objects.create(
            customer=customers[1],
            service=silk,
            staff=staff_one,
            date=tomorrow,
            status=WaitlistEntryStatus.WAITING,
            created_at=now - timedelta(hours=1),
        )

        user = _ensure_demo_user()
        DemoState.objects.update_or_create(
            pk=1,
            defaults={"last_seeded_at": now, "last_activity_at": now},
        )

    return {
        "services": Service.objects.count(),
        "staff": Staff.objects.count(),
        "customers": Customer.objects.count(),
        "appointments": Appointment.objects.count(),
        "waitlist": WaitlistEntry.objects.count(),
        "username": user.username,
    }


def _last_activity(state):
    return state.last_activity_at or state.last_seeded_at


def touch_activity(now=None):
    """Record activity from the demo user."""
    now = timezone.now() if now is None else now
    state = DemoState.objects.order_by("pk").first()
    if state is None:
        DemoState.objects.create(
            pk=1,
            last_seeded_at=now,
            last_activity_at=now,
        )
    else:
        DemoState.objects.filter(pk=state.pk).update(last_activity_at=now)


def maybe_reseed_on_entry(now=None):
    """Reset the shared demo if there has been no activity for ten minutes."""
    now = timezone.now() if now is None else now
    state = DemoState.objects.order_by("pk").first()
    if (
        state is not None
        and now - _last_activity(state) < DEMO_IDLE_TIMEOUT
    ):
        DemoState.objects.filter(pk=state.pk).update(last_activity_at=now)
        return False
    seed_demo(reset=True, now=now)
    return True


def maybe_reseed_on_login(user, now=None):
    """Refresh an idle demo dataset when the demo account logs in."""
    from django.conf import settings

    if not getattr(settings, "DEMO_MODE", False):
        return False
    if getattr(user, "username", None) != DEMO_USERNAME:
        return False

    return maybe_reseed_on_entry(now=now)


def maybe_reseed_public_demo(now=None):
    """Compatibility wrapper for demo entry through the landing page."""
    return maybe_reseed_on_entry(now=now)


def ensure_demo_user():
    """Make sure the demo account exists and has the public demo password."""
    return _ensure_demo_user()
