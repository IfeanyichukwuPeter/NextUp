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
