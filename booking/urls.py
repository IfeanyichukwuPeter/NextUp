from django.urls import path

from . import views

urlpatterns = [
    path("", views.schedule, name="schedule"),
    path("book/", views.book, name="book"),
    path(
        "appointments/<int:pk>/cancel/",
        views.appointment_cancel,
        name="appointment_cancel",
    ),
    path(
        "appointments/<int:pk>/complete/",
        views.appointment_complete,
        name="appointment_complete",
    ),
    path(
        "appointments/<int:pk>/no-show/",
        views.appointment_no_show,
        name="appointment_no_show",
    ),
    path(
        "appointments/<int:pk>/payment-link/",
        views.appointment_payment_link,
        name="appointment_payment_link",
    ),
    path("pay/<str:reference>/", views.pay, name="pay"),
    path("pay/<str:reference>/fake/", views.pay_fake, name="pay_fake"),
    path(
        "payments/<int:pk>/refunded/",
        views.payment_refunded,
        name="payment_refunded",
    ),
]
