from django.contrib import admin

from .forms import ServiceAdminForm
from .models import (
    Appointment,
    Customer,
    Payment,
    Service,
    Staff,
    WaitlistEntry,
    WaitlistOffer,
)
from .money import format_naira


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    form = ServiceAdminForm
    list_display = (
        "name",
        "duration_minutes",
        "price_naira",
        "deposit_naira",
        "active",
    )
    list_filter = ("active",)

    @admin.display(description="Price")
    def price_naira(self, obj):
        return format_naira(obj.price_kobo)

    @admin.display(description="Deposit")
    def deposit_naira(self, obj):
        return format_naira(obj.deposit_kobo)


@admin.register(Staff)
class StaffAdmin(admin.ModelAdmin):
    list_display = ("name", "active")
    list_filter = ("active",)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("name", "phone")
    search_fields = ("name", "phone")


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("customer", "staff", "service", "start_at", "status")
    list_filter = ("status",)
    readonly_fields = ("status",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        "reference",
        "appointment",
        "amount",
        "method",
        "status",
        "created_at",
        "paid_at",
        "refunded_at",
    )
    list_filter = ("method", "status")
    search_fields = ("reference", "appointment__customer__name")
    readonly_fields = (
        "appointment",
        "amount_kobo",
        "method",
        "reference",
        "status",
        "created_at",
        "paid_at",
        "refunded_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    @admin.display(description="Amount", ordering="amount_kobo")
    def amount(self, obj):
        return format_naira(obj.amount_kobo)


@admin.register(WaitlistEntry)
class WaitlistEntryAdmin(admin.ModelAdmin):
    list_display = ("customer", "service", "staff", "date", "status")
    list_filter = ("status", "date")


@admin.register(WaitlistOffer)
class WaitlistOfferAdmin(admin.ModelAdmin):
    list_display = ("entry", "staff", "start_at", "expires_at")
    search_fields = ("token", "entry__customer__name")

