import secrets

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from .money import format_naira, kobo_to_naira


class Service(models.Model):
    name = models.CharField(max_length=200)
    duration_minutes = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
    )
    price_kobo = models.PositiveIntegerField()
    deposit_kobo = models.PositiveIntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(duration_minutes__gt=0),
                name="service_duration_minutes_gt_0",
            ),
            models.CheckConstraint(
                condition=models.Q(deposit_kobo__lte=models.F("price_kobo")),
                name="service_deposit_kobo_lte_price_kobo",
            ),
        ]

    @property
    def price_naira(self):
        return kobo_to_naira(self.price_kobo)

    @property
    def deposit_naira(self):
        return kobo_to_naira(self.deposit_kobo)

    @property
    def price_display(self):
        return format_naira(self.price_kobo)

    @property
    def deposit_display(self):
        return format_naira(self.deposit_kobo)

    def __str__(self):
        return self.name


class Staff(models.Model):
    name = models.CharField(max_length=200)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Customer(models.Model):
    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=14, unique=True)

    def clean(self):
        super().clean()
        from .services import normalize_phone

        try:
            self.phone = normalize_phone(self.phone)
        except ValueError as exc:
            raise ValidationError({"phone": str(exc)}) from exc

    def save(self, *args, **kwargs):
        from .services import normalize_phone

        self.phone = normalize_phone(self.phone)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.phone})"


class AppointmentStatus(models.TextChoices):
    HELD = "HELD", "Held"
    CONFIRMED = "CONFIRMED", "Confirmed"
    CANCELLED = "CANCELLED", "Cancelled"
    COMPLETED = "COMPLETED", "Completed"
    NO_SHOW = "NO_SHOW", "No show"
    EXPIRED = "EXPIRED", "Expired"


# Convenient aliases for callers that prefer Status or module-level constants.
Status = AppointmentStatus
HELD = AppointmentStatus.HELD
CONFIRMED = AppointmentStatus.CONFIRMED
CANCELLED = AppointmentStatus.CANCELLED
COMPLETED = AppointmentStatus.COMPLETED
NO_SHOW = AppointmentStatus.NO_SHOW
EXPIRED = AppointmentStatus.EXPIRED


class Appointment(models.Model):
    Status = AppointmentStatus
    HELD = AppointmentStatus.HELD
    CONFIRMED = AppointmentStatus.CONFIRMED
    CANCELLED = AppointmentStatus.CANCELLED
    COMPLETED = AppointmentStatus.COMPLETED
    NO_SHOW = AppointmentStatus.NO_SHOW
    EXPIRED = AppointmentStatus.EXPIRED

    customer = models.ForeignKey(
        Customer,
        on_delete=models.PROTECT,
        related_name="appointments",
    )
    staff = models.ForeignKey(
        Staff,
        on_delete=models.PROTECT,
        related_name="appointments",
    )
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        related_name="appointments",
    )
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    status = models.CharField(
        max_length=20,
        choices=AppointmentStatus.choices,
        default=AppointmentStatus.HELD,
    )
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    deposit_kobo = models.PositiveIntegerField()
    created_at = models.DateTimeField(default=timezone.now)

    @property
    def deposit_display(self):
        return format_naira(self.deposit_kobo)

    def __str__(self):
        return f"{self.service} with {self.staff} at {self.start_at}"


def generate_payment_reference():
    return secrets.token_urlsafe(24)


class PaymentMethod(models.TextChoices):
    ONLINE = "ONLINE", "Online"
    CASH = "CASH", "Cash"


class PaymentStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    PAID = "PAID", "Paid"
    NEEDS_REFUND = "NEEDS_REFUND", "Needs refund"
    REFUNDED = "REFUNDED", "Refunded"


class WaitlistEntryStatus(models.TextChoices):
    WAITING = "WAITING", "Waiting"
    OFFERED = "OFFERED", "Offered"
    BOOKED = "BOOKED", "Booked"
    REMOVED = "REMOVED", "Removed"


WaitlistStatus = WaitlistEntryStatus
WAITING = WaitlistEntryStatus.WAITING
OFFERED = WaitlistEntryStatus.OFFERED
BOOKED = WaitlistEntryStatus.BOOKED
REMOVED = WaitlistEntryStatus.REMOVED


class WaitlistEntry(models.Model):
    Status = WaitlistEntryStatus
    WAITING = WaitlistEntryStatus.WAITING
    OFFERED = WaitlistEntryStatus.OFFERED
    BOOKED = WaitlistEntryStatus.BOOKED
    REMOVED = WaitlistEntryStatus.REMOVED

    customer = models.ForeignKey(
        Customer,
        on_delete=models.PROTECT,
        related_name="waitlist_entries",
    )
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        related_name="waitlist_entries",
    )
    staff = models.ForeignKey(
        Staff,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="waitlist_entries",
    )
    date = models.DateField()
    status = models.CharField(
        max_length=20,
        choices=WaitlistEntryStatus.choices,
        default=WaitlistEntryStatus.WAITING,
    )
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"{self.customer} - {self.service} ({self.date})"


def generate_waitlist_token():
    return secrets.token_urlsafe(24)


class WaitlistOffer(models.Model):
    entry = models.ForeignKey(
        WaitlistEntry,
        on_delete=models.PROTECT,
        related_name="offers",
    )
    appointment = models.OneToOneField(
        Appointment,
        on_delete=models.PROTECT,
        related_name="waitlist_offer",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_waitlist_token,
    )
    staff = models.ForeignKey(
        Staff,
        on_delete=models.PROTECT,
        related_name="waitlist_offers",
    )
    start_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "staff", "start_at"],
                name="waitlist_offer_unique_entry_staff_start",
            ),
        ]

    def __str__(self):
        return f"Offer {self.token} for {self.entry}"


class Payment(models.Model):
    Method = PaymentMethod
    Status = PaymentStatus
    PENDING = PaymentStatus.PENDING
    PAID = PaymentStatus.PAID
    NEEDS_REFUND = PaymentStatus.NEEDS_REFUND
    REFUNDED = PaymentStatus.REFUNDED
    ONLINE = PaymentMethod.ONLINE
    CASH = PaymentMethod.CASH

    appointment = models.ForeignKey(
        Appointment,
        on_delete=models.PROTECT,
        related_name="payments",
    )
    amount_kobo = models.PositiveIntegerField()
    method = models.CharField(
        max_length=10,
        choices=PaymentMethod.choices,
        default=PaymentMethod.ONLINE,
    )
    reference = models.CharField(
        max_length=64,
        unique=True,
        default=generate_payment_reference,
    )
    status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )
    created_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)

    @property
    def amount_naira(self):
        return kobo_to_naira(self.amount_kobo)

    @property
    def amount_display(self):
        return format_naira(self.amount_kobo)

    def __str__(self):
        return f"{self.reference} ({self.status})"


class ReminderKind(models.TextChoices):
    DAY_BEFORE = "DAY_BEFORE", "Day before"
    TWO_HOURS = "TWO_HOURS", "Two hours before"


class ReminderStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    SENT = "SENT", "Sent"
    FAILED = "FAILED", "Failed"


# Convenient aliases matching the other booking models.
DAY_BEFORE = ReminderKind.DAY_BEFORE
TWO_HOURS = ReminderKind.TWO_HOURS
PENDING = ReminderStatus.PENDING
SENT = ReminderStatus.SENT
FAILED = ReminderStatus.FAILED


class Reminder(models.Model):
    Kind = ReminderKind
    Status = ReminderStatus
    DAY_BEFORE = ReminderKind.DAY_BEFORE
    TWO_HOURS = ReminderKind.TWO_HOURS
    PENDING = ReminderStatus.PENDING
    SENT = ReminderStatus.SENT
    FAILED = ReminderStatus.FAILED

    appointment = models.ForeignKey(
        Appointment,
        on_delete=models.PROTECT,
        related_name="reminders",
    )
    kind = models.CharField(
        max_length=20,
        choices=ReminderKind.choices,
    )
    status = models.CharField(
        max_length=10,
        choices=ReminderStatus.choices,
        default=ReminderStatus.PENDING,
    )
    attempts = models.PositiveIntegerField(default=0)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["appointment", "kind"],
                name="reminder_unique_appointment_kind",
            ),
        ]

    def __str__(self):
        return f"{self.kind} reminder for {self.appointment_id} ({self.status})"


class DemoState(models.Model):
    """Tracks when the demo dataset was last seeded and last used."""

    last_seeded_at = models.DateTimeField(default=timezone.now)
    last_activity_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Demo state (last seeded {self.last_seeded_at})"
