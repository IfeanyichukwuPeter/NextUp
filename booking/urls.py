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
    path("waitlist/", views.waitlist_page, name="waitlist"),
    path("waitlist/add/", views.waitlist_add, name="waitlist_add"),
    path(
        "waitlist/remove/",
        views.waitlist_remove_form,
        name="waitlist_remove_form",
    ),
    path(
        "waitlist/<int:pk>/remove/",
        views.waitlist_remove,
        name="waitlist_remove",
    ),
    path(
        "offer/<str:token>/",
        views.waitlist_offer,
        name="waitlist_offer",
    ),
    path(
        "offer/<str:token>/claim/",
        views.waitlist_offer_claim,
        name="waitlist_offer_claim",
    ),
    path(
        "offer/<str:token>/decline/",
        views.waitlist_offer_decline,
        name="waitlist_offer_decline",
    ),
    path("demo/login/", views.demo_login, name="demo_login"),
    path("demo/reset/", views.demo_reset, name="demo_reset"),
    path("demo/run-jobs/", views.demo_run_jobs, name="demo_run_jobs"),
    path("pay/<str:reference>/", views.pay, name="pay"),
    path("pay/<str:reference>/fake/", views.pay_fake, name="pay_fake"),
    path(
        "payments/<int:pk>/refunded/",
        views.payment_refunded,
        name="payment_refunded",
    ),
]
