import re
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods, require_safe

from . import services
from .forms import BookingForm
from .models import Appointment, AppointmentStatus, Service, Staff
from .services import BookingError, available_slots, book_confirmed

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


@login_required
@require_safe
def schedule(request):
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
    for appointment in appointments:
        appointment.display_start = timezone.localtime(appointment.start_at)
        appointment.display_end = timezone.localtime(appointment.end_at)
        appointment.can_complete = now >= appointment.start_at

    context = {
        "selected_date": selected_date,
        "date": selected_date,
        "today": today,
        "previous_date": selected_date - timedelta(days=1),
        "next_date": selected_date + timedelta(days=1),
        "appointments": appointments,
        "now": now,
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
                    appointment = book_confirmed(
                        form.cleaned_data["name"],
                        form.cleaned_data["phone"],
                        selected_staff,
                        selected_service,
                        start_at,
                        now,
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
