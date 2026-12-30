from django import forms
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Service, Staff
from .services import normalize_phone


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
