from decimal import Decimal

from django import forms
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import PaymentMethod, Service, Staff
from .money import kobo_to_naira, naira_to_kobo
from .services import normalize_phone


class PaymentMethodField(forms.ChoiceField):
    def to_python(self, value):
        value = super().to_python(value)
        if isinstance(value, str):
            value = value.strip().upper()
        return value


class BookingForm(forms.Form):
    name = forms.CharField(
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "name",
                "placeholder": "e.g. Ada Okafor",
            }
        ),
    )
    phone = forms.CharField(
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "type": "tel",
                "inputmode": "tel",
                "autocomplete": "tel",
                "placeholder": "08012345678",
            }
        ),
    )
    service = forms.ModelChoiceField(queryset=Service.objects.none())
    staff = forms.ModelChoiceField(queryset=Staff.objects.none())
    start_at = forms.CharField()
    payment_method = PaymentMethodField(
        choices=[
            (PaymentMethod.ONLINE, "Send payment link"),
            (PaymentMethod.CASH, "Deposit taken in cash"),
        ],
        required=False,
        initial=PaymentMethod.ONLINE,
        widget=forms.RadioSelect,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["service"].queryset = Service.objects.filter(active=True)
        self.fields["staff"].queryset = Staff.objects.filter(active=True)

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Enter the customer's name.")
        return name

    def clean_phone(self):
        try:
            return normalize_phone(self.cleaned_data["phone"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean_start_at(self):
        raw = self.cleaned_data["start_at"].strip()
        value = parse_datetime(raw)
        if value is None:
            raise forms.ValidationError("Enter a valid start time.")
        if timezone.is_naive(value):
            raise forms.ValidationError("Start time must include a timezone offset.")
        return value

    def clean_payment_method(self):
        return self.cleaned_data.get("payment_method") or PaymentMethod.ONLINE


class WaitlistForm(forms.Form):
    name = forms.CharField(
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "name",
                "placeholder": "e.g. Ada Okafor",
            }
        ),
    )
    phone = forms.CharField(
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "type": "tel",
                "inputmode": "tel",
                "autocomplete": "tel",
                "placeholder": "08012345678",
            }
        ),
    )
    service = forms.ModelChoiceField(queryset=Service.objects.none())
    staff = forms.ModelChoiceField(
        queryset=Staff.objects.none(),
        required=False,
        empty_label="Anyone",
    )
    date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["service"].queryset = Service.objects.filter(active=True)
        self.fields["staff"].queryset = Staff.objects.filter(active=True)

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if not name:
            raise forms.ValidationError("Enter the customer's name.")
        return name

    def clean_phone(self):
        try:
            return normalize_phone(self.cleaned_data["phone"])
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc


class ServiceAdminForm(forms.ModelForm):
    price_naira = forms.DecimalField(
        label="Price (₦)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}
        ),
        help_text="Enter the price in naira, e.g. 15000.00.",
    )
    deposit_naira = forms.DecimalField(
        label="Deposit (₦)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}
        ),
        help_text="Enter the deposit in naira. It cannot exceed the price.",
    )

    class Meta:
        model = Service
        fields = [
            "name",
            "duration_minutes",
            "price_naira",
            "deposit_naira",
            "active",
        ]

    def __init__(self, *args, **kwargs):
        data = kwargs.get("data")
        if data is not None:
            # Accept simple price/deposit aliases from admin POSTs.
            if "price_naira" not in data and "price" in data:
                data = data.copy()
                data["price_naira"] = data["price"]
                kwargs["data"] = data
            if "deposit_naira" not in data and "deposit" in data:
                data = data.copy()
                data["deposit_naira"] = data["deposit"]
                kwargs["data"] = data
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial["price_naira"] = kobo_to_naira(
                self.instance.price_kobo
            )
            self.initial["deposit_naira"] = kobo_to_naira(
                self.instance.deposit_kobo
            )
        else:
            self.initial.setdefault("deposit_naira", Decimal("0.00"))

    def clean(self):
        cleaned_data = super().clean()
        price = cleaned_data.get("price_naira")
        deposit = cleaned_data.get("deposit_naira")

        if price is not None and deposit is not None and deposit > price:
            self.add_error(
                "deposit_naira",
                "Deposit cannot be more than the price.",
            )

        if price is not None:
            try:
                self.instance.price_kobo = naira_to_kobo(price)
            except ValueError as exc:
                self.add_error("price_naira", str(exc))
        if deposit is not None:
            try:
                self.instance.deposit_kobo = naira_to_kobo(deposit)
            except ValueError as exc:
                self.add_error("deposit_naira", str(exc))
        return cleaned_data
