from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from booking.admin import PaymentAdmin, ServiceAdmin
from booking.forms import ServiceAdminForm
from booking.models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Service,
    Staff,
)
from booking.money import format_naira, kobo_to_naira, naira_to_kobo

LAGOS = ZoneInfo("Africa/Lagos")


class MoneyConversionTests(TestCase):
    def test_naira_to_kobo_uses_exact_decimal_values(self):
        cases = [
            ("15000", 1500000),
            ("15000.00", 1500000),
            ("15000.5", 1500050),
            ("15000.50", 1500050),
            ("0.01", 1),
            ("0", 0),
            (Decimal("15000.99"), 1500099),
            (Decimal("0.10"), 10),
            (15000, 1500000),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = naira_to_kobo(raw)
                self.assertEqual(result, expected)
                self.assertIsInstance(result, int)

    def test_kobo_to_naira_returns_two_place_decimals(self):
        cases = [
            (1500000, Decimal("15000.00")),
            (1500050, Decimal("15000.50")),
            (5050, Decimal("50.50")),
            (1, Decimal("0.01")),
            (0, Decimal("0.00")),
            (123456789, Decimal("1234567.89")),
        ]
        for kobo, expected in cases:
            with self.subTest(kobo=kobo):
                result = kobo_to_naira(kobo)
                self.assertEqual(result, expected)
                self.assertIsInstance(result, Decimal)

    def test_format_naira_matches_expected_style(self):
        self.assertEqual(format_naira(1500000), "₦15,000.00")
        self.assertEqual(format_naira(5050), "₦50.50")
        self.assertEqual(format_naira(0), "₦0.00")
        self.assertEqual(format_naira(123456789), "₦1,234,567.89")

    def test_naira_to_kobo_rejects_floats(self):
        for value in (15000.0, 0.1, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    naira_to_kobo(value)

    def test_naira_to_kobo_rejects_negatives(self):
        for value in ("-0.01", "-1", Decimal("-15000"), -15000):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    naira_to_kobo(value)

    def test_naira_to_kobo_rejects_more_than_two_decimal_places(self):
        for value in (
            "1.001",
            "15000.555",
            "1.500",
            Decimal("10.123"),
            Decimal("0.001"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    naira_to_kobo(value)

    def test_naira_to_kobo_rejects_invalid_and_non_finite_values(self):
        for value in (
            "",
            "abc",
            None,
            True,
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    naira_to_kobo(value)

    def test_kobo_conversion_and_formatting_reject_non_kobo_values(self):
        for value in (1.5, "1500", True, -1, None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    kobo_to_naira(value)
                with self.assertRaises(ValueError):
                    format_naira(value)


class ServiceAdminFormTests(TestCase):
    def valid_data(self, **overrides):
        data = {
            "name": "Braids",
            "duration_minutes": 60,
            "price_naira": "15000.00",
            "deposit_naira": "5000.00",
            "active": True,
        }
        data.update(overrides)
        return data

    def test_form_saves_naira_input_as_integer_kobo(self):
        form = ServiceAdminForm(
            data=self.valid_data(
                price_naira="15000.50", deposit_naira="5000.25"
            )
        )
        self.assertTrue(form.is_valid(), form.errors)
        service = form.save()
        self.assertEqual(service.price_kobo, 1500050)
        self.assertEqual(service.deposit_kobo, 500025)
        self.assertIsInstance(service.price_kobo, int)
        self.assertIsInstance(service.deposit_kobo, int)

        service.refresh_from_db()
        self.assertEqual(service.price_kobo, 1500050)
        self.assertEqual(service.deposit_kobo, 500025)
        self.assertEqual(service.price_display, "₦15,000.50")
        self.assertEqual(service.deposit_display, "₦5,000.25")
        self.assertEqual(service.price_naira, Decimal("15000.50"))
        self.assertEqual(service.deposit_naira, Decimal("5000.25"))

    def test_form_initialises_existing_service_in_naira(self):
        service = Service.objects.create(
            name="Braids",
            duration_minutes=60,
            price_kobo=1500000,
            deposit_kobo=500000,
        )
        form = ServiceAdminForm(instance=service)
        self.assertEqual(form["price_naira"].value(), Decimal("15000.00"))
        self.assertEqual(form["deposit_naira"].value(), Decimal("5000.00"))

    def test_form_rejects_negative_values(self):
        for field in ("price_naira", "deposit_naira"):
            with self.subTest(field=field):
                form = ServiceAdminForm(data=self.valid_data(**{field: "-1.00"}))
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

    def test_form_rejects_more_than_two_decimal_places(self):
        for field in ("price_naira", "deposit_naira"):
            with self.subTest(field=field):
                form = ServiceAdminForm(
                    data=self.valid_data(**{field: "100.001"})
                )
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

    def test_form_rejects_deposit_greater_than_price(self):
        before = Service.objects.count()
        form = ServiceAdminForm(
            data=self.valid_data(
                price_naira="15000.00", deposit_naira="15000.01"
            )
        )
        self.assertFalse(form.is_valid())
        self.assertIn("deposit_naira", form.errors)
        self.assertEqual(Service.objects.count(), before)

    def test_form_allows_deposit_equal_to_price(self):
        form = ServiceAdminForm(
            data=self.valid_data(
                price_naira="15000.00", deposit_naira="15000.00"
            )
        )
        self.assertTrue(form.is_valid(), form.errors)
        service = form.save()
        self.assertEqual(service.price_kobo, service.deposit_kobo)


class ServiceAdminViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="secret-pass"
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_service_admin_uses_service_admin_form_and_naira_display(self):
        model_admin = admin.site._registry[Service]
        self.assertIsInstance(model_admin, ServiceAdmin)
        self.assertIs(model_admin.form, ServiceAdminForm)
        self.assertIn("price_naira", model_admin.list_display)
        self.assertIn("deposit_naira", model_admin.list_display)

    def test_add_view_accepts_naira_and_changelist_shows_formatted_money(self):
        add_url = reverse("admin:booking_service_add")
        response = self.client.get(add_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="price_naira"')
        self.assertContains(response, 'name="deposit_naira"')
        self.assertContains(response, "Price (₦)")
        self.assertContains(response, "Deposit (₦)")

        saved = self.client.post(
            add_url,
            {
                "name": "Braids",
                "duration_minutes": 60,
                "price_naira": "15000.00",
                "deposit_naira": "5000.00",
                "active": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(saved.status_code, 302)
        service = Service.objects.get(name="Braids")
        self.assertEqual(service.price_kobo, 1500000)
        self.assertEqual(service.deposit_kobo, 500000)

        changelist = self.client.get(reverse("admin:booking_service_changelist"))
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "₦15,000.00")
        self.assertContains(changelist, "₦5,000.00")

        change_url = reverse(
            "admin:booking_service_change", args=[service.pk]
        )
        change_page = self.client.get(change_url)
        self.assertEqual(change_page.status_code, 200)
        self.assertContains(change_page, "15000.00")
        self.assertContains(change_page, "5000.00")

        edited = self.client.post(
            change_url,
            {
                "name": "Braids",
                "duration_minutes": 60,
                "price_naira": "20000.25",
                "deposit_naira": "7500.50",
                "active": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(edited.status_code, 302)
        service.refresh_from_db()
        self.assertEqual(service.price_kobo, 2000025)
        self.assertEqual(service.deposit_kobo, 750050)

    def test_admin_add_rejects_invalid_naira_values(self):
        add_url = reverse("admin:booking_service_add")
        bad_posts = [
            {"price_naira": "15000.001", "deposit_naira": "1000.00"},
            {"price_naira": "-1.00", "deposit_naira": "0.00"},
            {"price_naira": "15000.00", "deposit_naira": "-1.00"},
            {"price_naira": "15000.00", "deposit_naira": "15000.01"},
        ]
        for index, money_fields in enumerate(bad_posts):
            with self.subTest(money_fields=money_fields):
                data = {
                    "name": f"Bad {index}",
                    "duration_minutes": 60,
                    "active": "on",
                    "_save": "Save",
                    **money_fields,
                }
                response = self.client.post(add_url, data)
                self.assertEqual(response.status_code, 200)
        self.assertEqual(Service.objects.count(), 0)

    def test_payment_admin_shows_formatted_naira(self):
        customer = Customer.objects.create(name="Ada", phone="08012345678")
        staff = Staff.objects.create(name="Tola")
        service = Service.objects.create(
            name="Cut", duration_minutes=60, price_kobo=1500000, deposit_kobo=500000
        )
        start = datetime(2030, 1, 10, 11, 0, tzinfo=LAGOS)
        appointment = Appointment.objects.create(
            customer=customer,
            staff=staff,
            service=service,
            start_at=start,
            end_at=start + timedelta(hours=1),
            status=AppointmentStatus.HELD,
            hold_expires_at=start,
            deposit_kobo=500000,
        )
        Payment.objects.create(
            appointment=appointment,
            amount_kobo=500000,
            method=PaymentMethod.ONLINE,
            status=PaymentStatus.PENDING,
        )
        model_admin = admin.site._registry[Payment]
        self.assertIsInstance(model_admin, PaymentAdmin)

        response = self.client.get(reverse("admin:booking_payment_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "₦5,000.00")
        self.assertNotContains(response, "500000")
