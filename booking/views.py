import re
from datetime import date, datetime, time, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.management import call_command
from django.db.models import Q
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods, require_safe

from . import demo, payments, services, waitlist as waitlist_service
from .forms import BookingForm, WaitlistForm
from .money import format_naira
from .models import (
    Appointment,
    AppointmentStatus,
    Customer,
    Payment,
    PaymentMethod,
    PaymentStatus,
    Service,
    Staff,
    WaitlistEntry,
    WaitlistEntryStatus,
    WaitlistOffer,
)
from .services import BookingError, available_slots, book_appointment

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TAKEN_SLOT_MESSAGE = "That slot was just taken. Please choose another time."

ACTION_CONFIG = {
    "cancel": {
        "title": "Cancel appointment?",
        "button": "Yes, cancel appointment",
        "success": "Appointment cancelled.",
        "helper": "This frees the time slot for another booking. The status change cannot be undone.",
        "service": services.cancel,
    },
    "complete": {
        "title": "Complete appointment?",
        "button": "Yes, complete appointment",
        "success": "Appointment marked as completed.",
        "helper": "Confirm that this appointment has been completed.",
        "service": services.complete,
    },
    "no_show": {
        "title": "Mark appointment as no-show?",
        "button": "Yes, mark as no-show",
        "success": "Appointment marked as no-show.",
        "helper": "Record that the customer did not arrive for this appointment.",
        "service": services.mark_no_show,
    },
}


def _parse_date_or_today(raw, today=None):
    if today is None:
        today = timezone.localdate()
    if raw and DATE_PATTERN.fullmatch(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return today


def _day_bounds(day):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), tz)
    return start, end


def _day_url(day):
    return f"{reverse('schedule')}?date={day.isoformat()}"


def _local_date(value):
    return timezone.localtime(value).date()





def _parse_pk(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _active_service(raw):
    pk = _parse_pk(raw)
    if pk is None:
        return None
    return Service.objects.filter(pk=pk, active=True).first()


def _active_staff(raw):
    pk = _parse_pk(raw)
    if pk is None:
        return None
    return Staff.objects.filter(pk=pk, active=True).first()


def _as_time_setting(value):
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        return time.fromisoformat(value)
    return time(int(value), 0)


def _is_grid_start(start_at, day, service):
    local_start = timezone.localtime(start_at)
    if local_start.date() != day:
        return False

    tz = timezone.get_current_timezone()
    open_at = timezone.make_aware(
        datetime.combine(day, _as_time_setting(settings.BOOKING_OPEN_TIME)), tz
    )
    close_at = timezone.make_aware(
        datetime.combine(day, _as_time_setting(settings.BOOKING_CLOSE_TIME)), tz
    )
    end_at = start_at + timedelta(minutes=service.duration_minutes)
    if start_at < open_at or end_at > close_at:
        return False

    step_minutes = int(settings.BOOKING_SLOT_MINUTES)
    if step_minutes <= 0:
        return False
    return (start_at - open_at) % timedelta(minutes=step_minutes) == timedelta(0)


def _unavailable_slot_message(start_at, day, service, now):
    if start_at < now:
        return "That time has already passed. Please choose a later slot."
    if _is_grid_start(start_at, day, service):
        return TAKEN_SLOT_MESSAGE
    return "Please choose one of the available time slots."


def _demo_mode_enabled():
    return bool(getattr(settings, "DEMO_MODE", False))


def _require_demo_mode(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not _demo_mode_enabled():
            raise Http404
        return view(request, *args, **kwargs)

    return wrapped


@require_safe
def schedule(request):
    if not request.user.is_authenticated:
        if _demo_mode_enabled():
            return render(request, "booking/demo_landing.html")
        return redirect_to_login(request.get_full_path())

    now = timezone.now()
    today = timezone.localdate(now)
    selected_date = _parse_date_or_today(request.GET.get("date"), today=today)
    day_start, next_day_start = _day_bounds(selected_date)

    visible_statuses = Q(
        status__in=[
            AppointmentStatus.CONFIRMED,
            AppointmentStatus.COMPLETED,
            AppointmentStatus.NO_SHOW,
        ]
    ) | Q(status=AppointmentStatus.HELD, hold_expires_at__gt=now)

    appointments = list(
        Appointment.objects.filter(
            start_at__gte=day_start,
            start_at__lt=next_day_start,
        )
        .filter(visible_statuses)
        .select_related("customer", "staff", "service")
        .order_by("start_at", "pk")
    )
    payments_by_appointment = {}
    for payment in Payment.objects.filter(
        appointment_id__in=[appointment.pk for appointment in appointments]
    ).order_by("created_at", "pk"):
        payments_by_appointment[payment.appointment_id] = payment

    for appointment in appointments:
        appointment.display_start = timezone.localtime(appointment.start_at)
        appointment.display_end = timezone.localtime(appointment.end_at)
        appointment.can_complete = now >= appointment.start_at
        payment = payments_by_appointment.get(appointment.pk)
        appointment.payment = payment
        if appointment.deposit_kobo == 0:
            appointment.deposit_state = "No deposit"
        elif payment is None or payment.status == PaymentStatus.PENDING:
            appointment.deposit_state = "Awaiting"
        elif payment.status == PaymentStatus.PAID:
            appointment.deposit_state = (
                "Paid cash"
                if payment.method == PaymentMethod.CASH
                else "Paid online"
            )
        else:
            appointment.deposit_state = "Needs refund"

    refund_alerts = list(
        Payment.objects.filter(
            Q(status=PaymentStatus.NEEDS_REFUND)
            | Q(
                status=PaymentStatus.PAID,
                appointment__status=AppointmentStatus.CANCELLED,
            )
        )
        .select_related(
            "appointment__customer",
            "appointment__service",
            "appointment__staff",
        )
        .order_by("created_at", "pk")
    )
    for payment in refund_alerts:
        payment.refund_label = (
            "Needs refund"
            if payment.status == PaymentStatus.NEEDS_REFUND
            else "Cancelled: decide refund"
        )

    demo_booking_service = None
    demo_booking_staff = None
    demo_cancel_appointment = None
    if _demo_mode_enabled():
        demo_booking_service = (
            Service.objects.filter(active=True, deposit_kobo__gt=0)
            .order_by("pk")
            .first()
        )
        demo_booking_staff = Staff.objects.filter(active=True).order_by("pk").first()
        waiting_entries = list(
            WaitlistEntry.objects.filter(status=WaitlistEntryStatus.WAITING)
        )
        minimum_notice = timedelta(
            minutes=int(settings.WAITLIST_MINIMUM_NOTICE_MINUTES)
        )
        candidates = (
            Appointment.objects.filter(
                status=AppointmentStatus.CONFIRMED,
                start_at__gt=now,
            )
            .select_related("customer", "service", "staff")
            .order_by("start_at", "pk")
        )
        for appointment in candidates:
            if appointment.start_at - now < minimum_notice:
                continue
            appointment_day = _local_date(appointment.start_at)
            if any(
                entry.date == appointment_day
                and entry.service_id == appointment.service_id
                and (
                    entry.staff_id is None
                    or entry.staff_id == appointment.staff_id
                )
                for entry in waiting_entries
            ):
                demo_cancel_appointment = appointment
                break

    context = {
        "selected_date": selected_date,
        "date": selected_date,
        "today": today,
        "tomorrow": today + timedelta(days=1),
        "previous_date": selected_date - timedelta(days=1),
        "next_date": selected_date + timedelta(days=1),
        "appointments": appointments,
        "needs_refund_payments": refund_alerts,
        "refund_alerts": refund_alerts,
        "now": now,
        "demo_booking_service": demo_booking_service,
        "demo_booking_staff": demo_booking_staff,
        "demo_cancel_appointment": demo_cancel_appointment,
    }
    return render(request, "booking/schedule.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def book(request):
    now = timezone.now()
    today = timezone.localdate(now)
    services_qs = Service.objects.filter(active=True).order_by("name")
    staff_qs = Staff.objects.filter(active=True).order_by("name")
    selected_service = None
    selected_staff = None
    selected_date = _parse_date_or_today(None, today=today)
    slots = []
    bound_start_at = None

    if request.method == "POST":
        selected_service = _active_service(request.POST.get("service"))
        selected_staff = _active_staff(request.POST.get("staff"))
        form = BookingForm(request.POST)
        raw_start_at = (request.POST.get("start_at") or "").strip()
        parsed_raw = parse_datetime(raw_start_at)

        if form.is_valid():
            selected_service = form.cleaned_data["service"]
            selected_staff = form.cleaned_data["staff"]
            start_at = form.cleaned_data["start_at"]
            bound_start_at = start_at
            selected_date = _local_date(start_at)
            slots = available_slots(selected_staff, selected_service, selected_date, now)

            if start_at not in slots:
                messages.error(
                    request,
                    _unavailable_slot_message(
                        start_at, selected_date, selected_service, now
                    ),
                )
            else:
                try:
                    appointment, payment = book_appointment(
                        form.cleaned_data["name"],
                        form.cleaned_data["phone"],
                        selected_staff,
                        selected_service,
                        start_at,
                        payment_method=form.cleaned_data["payment_method"],
                        now=now,
                    )
                except BookingError as exc:
                    message = str(exc)
                    if message == "Slot is not available.":
                        message = TAKEN_SLOT_MESSAGE
                    messages.error(request, message)
                    slots = available_slots(
                        selected_staff, selected_service, selected_date, now
                    )
                else:
                    appointment_day = _local_date(appointment.start_at)
                    local_start = timezone.localtime(appointment.start_at)
                    if (
                        payment is not None
                        and payment.method == PaymentMethod.ONLINE
                        and appointment.status == AppointmentStatus.HELD
                    ):
                        messages.success(
                            request,
                            f"Booking held for {appointment.customer.name} at "
                            f"{local_start:%H:%M}. Send the payment link to confirm.",
                        )
                        return redirect("appointment_payment_link", pk=appointment.pk)
                    messages.success(
                        request,
                        f"Appointment booked for {appointment.customer.name} "
                        f"at {local_start:%H:%M}.",
                    )
                    return redirect(_day_url(appointment_day))
        else:
            for field_errors in form.errors.values():
                for error in field_errors:
                    messages.error(request, error)

            if parsed_raw is not None and timezone.is_aware(parsed_raw):
                bound_start_at = parsed_raw
                selected_date = _local_date(parsed_raw)
            else:
                selected_date = _parse_date_or_today(
                    request.POST.get("date"), today=today
                )

            if selected_service is not None and selected_staff is not None:
                slots = available_slots(
                    selected_staff, selected_service, selected_date, now
                )
    else:
        raw_service = request.GET.get("service")
        raw_staff = request.GET.get("staff")
        selected_service = _active_service(raw_service)
        selected_staff = _active_staff(raw_staff)
        selected_date = _parse_date_or_today(request.GET.get("date"), today=today)
        form = BookingForm()

        invalid_selection = (
            raw_service not in (None, "") and selected_service is None
        ) or (raw_staff not in (None, "") and selected_staff is None)
        if invalid_selection:
            messages.error(request, "Please choose an active service and staff member.")

        if selected_service is not None and selected_staff is not None:
            slots = available_slots(
                selected_staff, selected_service, selected_date, now
            )

    context = {
        "form": form,
        "services": services_qs,
        "staff_members": staff_qs,
        "selected_service": selected_service,
        "selected_staff": selected_staff,
        "selected_date": selected_date,
        "today": today,
        "slots": slots,
        "bound_start_at": bound_start_at,
        "previous_date": selected_date - timedelta(days=1),
        "next_date": selected_date + timedelta(days=1),
        "now": now,
    }
    return render(request, "booking/book.html", context)


def _can_perform_action(appointment, action, now):
    if action == "cancel":
        return appointment.status in {
            AppointmentStatus.HELD,
            AppointmentStatus.CONFIRMED,
        }
    return (
        appointment.status == AppointmentStatus.CONFIRMED
        and now >= appointment.start_at
    )


def _action_unavailable_message(appointment, action, now):
    if action == "cancel":
        return "This appointment can no longer be cancelled."
    if appointment.status != AppointmentStatus.CONFIRMED:
        verb = "completed" if action == "complete" else "marked as no-show"
        return f"Only confirmed appointments can be {verb}."
    if now < appointment.start_at:
        return "This appointment can only be updated once it has started."
    return "This action is not available for this appointment."


def _handle_action(request, pk, action):
    appointment = get_object_or_404(
        Appointment.objects.select_related("customer", "staff", "service"),
        pk=pk,
    )
    config = ACTION_CONFIG[action]
    now = timezone.now()

    if request.method == "POST":
        try:
            config["service"](appointment, now)
        except BookingError as exc:
            messages.error(request, str(exc))
            appointment.refresh_from_db()
        else:
            messages.success(request, config["success"])
            return redirect(_day_url(_local_date(appointment.start_at)))

    context = {
        "appointment": appointment,
        "action": action,
        "action_config": config,
        "display_start": timezone.localtime(appointment.start_at),
        "display_end": timezone.localtime(appointment.end_at),
        "appointment_day": _local_date(appointment.start_at),
        "can_perform": _can_perform_action(appointment, action, now),
        "unavailable_message": _action_unavailable_message(appointment, action, now),
        "now": now,
    }
    return render(request, "booking/confirm_action.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def appointment_cancel(request, pk):
    return _handle_action(request, pk, "cancel")


@login_required
@require_http_methods(["GET", "POST"])
def appointment_complete(request, pk):
    return _handle_action(request, pk, "complete")


@login_required
@require_http_methods(["GET", "POST"])
def appointment_no_show(request, pk):
    return _handle_action(request, pk, "no_show")


@require_safe
def pay(request, reference):
    payment = get_object_or_404(
        Payment.objects.select_related("appointment__service"),
        reference=reference,
    )
    now = timezone.now()
    appointment = payment.appointment
    state = payments.pay_state(payment, now)
    expires_at = appointment.hold_expires_at
    context = {
        "payment": payment,
        "state": state,
        "service_name": appointment.service.name,
        "start_at": timezone.localtime(appointment.start_at),
        "end_at": timezone.localtime(appointment.end_at),
        "amount_display": format_naira(payment.amount_kobo),
        "expires_at": timezone.localtime(expires_at) if expires_at else None,
        "paid_at": timezone.localtime(payment.paid_at) if payment.paid_at else None,
        "fake_enabled": payments.fake_payments_enabled(),
        "fake_pay_url": reverse(
            "pay_fake", kwargs={"reference": payment.reference}
        ),
    }
    return render(request, "booking/pay.html", context)


def pay_fake(request, reference):
    if not payments.fake_payments_enabled():
        raise Http404
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    payment = get_object_or_404(
        Payment.objects.select_related("appointment"),
        reference=reference,
    )
    now = timezone.now()
    try:
        result = payments.complete_fake_payment(payment, now)
    except BookingError as exc:
        messages.error(request, str(exc))
    else:
        if result.status == PaymentStatus.PAID:
            messages.success(request, "Payment received.")
        elif result.status == PaymentStatus.NEEDS_REFUND:
            messages.warning(
                request,
                "This payment needs a refund because the slot is no longer available.",
            )
    return redirect("pay", reference=reference)


def _can_refund_payment(payment):
    return payment.status == PaymentStatus.NEEDS_REFUND or (
        payment.status == PaymentStatus.PAID
        and payment.appointment.status == AppointmentStatus.CANCELLED
    )


@login_required
@require_http_methods(["GET", "POST"])
def payment_refunded(request, pk):
    payment = get_object_or_404(
        Payment.objects.select_related(
            "appointment__customer",
            "appointment__service",
            "appointment__staff",
        ),
        pk=pk,
    )
    now = timezone.now()
    if request.method == "POST":
        try:
            services.mark_refunded(payment, now)
        except BookingError as exc:
            messages.error(request, str(exc))
            payment.refresh_from_db()
        else:
            messages.success(request, "Payment marked as refunded.")
            return redirect(_day_url(_local_date(payment.appointment.start_at)))

    context = {
        "payment": payment,
        "appointment": payment.appointment,
        "display_start": timezone.localtime(payment.appointment.start_at),
        "display_end": timezone.localtime(payment.appointment.end_at),
        "appointment_day": _local_date(payment.appointment.start_at),
        "can_perform": _can_refund_payment(payment),
        "now": now,
    }
    return render(request, "booking/confirm_refund.html", context)


@login_required
@require_safe
def waitlist_page(request):
    now = timezone.now()
    entries = list(
        WaitlistEntry.objects.select_related(
            "customer", "service", "staff"
        )
        .prefetch_related("offers__appointment")
        .order_by("created_at", "pk")
    )
    for entry in entries:
        active_offer = None
        for offer in entry.offers.all():
            if (
                offer.appointment.status == AppointmentStatus.HELD
                and offer.expires_at > now
            ):
                active_offer = offer
                break
        entry.active_offer = active_offer
        entry.offer_url = (
            request.build_absolute_uri(
                reverse("waitlist_offer", kwargs={"token": active_offer.token})
            )
            if active_offer is not None
            else None
        )

    context = {
        "entries": entries,
        "form": WaitlistForm(),
        "services": Service.objects.filter(active=True).order_by("name"),
        "staff_members": Staff.objects.filter(active=True).order_by("name"),
        "now": now,
    }
    return render(request, "booking/waitlist.html", context)


@login_required
@require_http_methods(["POST"])
def waitlist_add(request):
    now = timezone.now()
    form = WaitlistForm(request.POST)
    if form.is_valid():
        customer, _created = Customer.objects.get_or_create(
            phone=form.cleaned_data["phone"],
            defaults={"name": form.cleaned_data["name"]},
        )
        WaitlistEntry.objects.create(
            customer=customer,
            service=form.cleaned_data["service"],
            staff=form.cleaned_data.get("staff"),
            date=form.cleaned_data["date"],
            status=WaitlistEntryStatus.WAITING,
            created_at=now,
        )
        messages.success(request, f"{customer.name} added to the waitlist.")
    else:
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, error)
    return redirect("waitlist")


@login_required
@require_http_methods(["POST"])
def waitlist_remove(request, pk):
    entry = get_object_or_404(WaitlistEntry, pk=pk)
    waitlist_service.remove_entry(entry, timezone.now())
    messages.success(request, "Removed from the waitlist.")
    return redirect("waitlist")


@login_required
@require_http_methods(["POST"])
def waitlist_remove_form(request):
    raw_pk = (
        request.POST.get("entry")
        or request.POST.get("pk")
        or request.POST.get("id")
    )
    pk = _parse_pk(raw_pk)
    if pk is None:
        raise Http404
    return waitlist_remove(request, pk)


@require_safe
def waitlist_offer(request, token):
    offer = get_object_or_404(
        WaitlistOffer.objects.select_related(
            "entry__service", "staff", "appointment"
        ),
        token=token,
    )
    now = timezone.now()
    state = waitlist_service.offer_state(offer, now)
    appointment = offer.appointment
    context = {
        "token": offer.token,
        "state": state,
        "service_name": offer.entry.service.name,
        "start_at": timezone.localtime(offer.start_at),
        "end_at": timezone.localtime(appointment.end_at),
        "expires_at": timezone.localtime(offer.expires_at),
        "deposit_required": offer.entry.service.deposit_kobo > 0,
        "amount_display": format_naira(offer.entry.service.deposit_kobo),
        "claim_url": reverse(
            "waitlist_offer_claim", kwargs={"token": offer.token}
        ),
        "decline_url": reverse(
            "waitlist_offer_decline", kwargs={"token": offer.token}
        ),
    }
    return render(request, "booking/offer.html", context)


@require_http_methods(["POST"])
def waitlist_offer_claim(request, token):
    offer = get_object_or_404(WaitlistOffer, token=token)
    now = timezone.now()
    try:
        appointment, payment = waitlist_service.claim_offer(offer, now)
    except BookingError as exc:
        messages.error(request, str(exc))
        return redirect("waitlist_offer", token=token)

    if payment is not None and payment.status == PaymentStatus.PENDING:
        messages.success(
            request, "Offer claimed. Pay the deposit to confirm your booking."
        )
        return redirect("pay", reference=payment.reference)
    messages.success(request, "Offer claimed. Your appointment is confirmed.")
    return redirect("waitlist_offer", token=token)


@require_http_methods(["POST"])
def waitlist_offer_decline(request, token):
    offer = get_object_or_404(WaitlistOffer, token=token)
    now = timezone.now()
    try:
        waitlist_service.decline_offer(offer, now)
    except BookingError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Offer declined.")
    return redirect("waitlist_offer", token=token)


@_require_demo_mode
@require_http_methods(["POST"])
def demo_login(request):
    now = timezone.now()
    demo.maybe_reseed_public_demo(now=now)
    user = demo.ensure_demo_user()
    login(
        request,
        user,
        backend="django.contrib.auth.backends.ModelBackend",
    )
    messages.success(request, "You are signed in to the demo salon.")
    return redirect("schedule")


@_require_demo_mode
@login_required
@require_http_methods(["POST"])
def demo_reset(request):
    demo.seed_demo(reset=True, now=timezone.now())
    messages.success(request, "Demo data reset.")
    return redirect("schedule")


@login_required
@require_http_methods(["POST"])
def demo_run_jobs(request):
    if not getattr(settings, "DEMO_MODE", False):
        raise Http404
    call_command("run_jobs")
    messages.success(request, "Reminders and waitlist processed.")
    return redirect("schedule")


@login_required
@require_safe
def appointment_payment_link(request, pk):
    appointment = get_object_or_404(
        Appointment.objects.select_related("customer", "staff", "service"),
        pk=pk,
    )
    payment = (
        appointment.payments.select_related("appointment")
        .order_by("-created_at", "-pk")
        .first()
    )
    if payment is None:
        raise Http404
    now = timezone.now()
    expires_at = appointment.hold_expires_at
    context = {
        "appointment": appointment,
        "payment": payment,
        "pay_url": payments.payment_link_url(request, payment.reference),
        "expires_at": timezone.localtime(expires_at) if expires_at else None,
        "is_expired": expires_at is None or now >= expires_at,
        "display_start": timezone.localtime(appointment.start_at),
        "display_end": timezone.localtime(appointment.end_at),
        "amount_display": format_naira(payment.amount_kobo),
    }
    return render(request, "booking/payment_link.html", context)
