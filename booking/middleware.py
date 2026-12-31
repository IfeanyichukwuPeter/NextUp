"""Middleware for tracking activity in the shared demo."""

from django.conf import settings
from django.utils import timezone

from . import demo


class DemoActivityMiddleware:
    """Record the last request time from the demo user."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if (
            getattr(settings, "DEMO_MODE", False)
            and user is not None
            and getattr(user, "is_authenticated", False)
            and user.get_username() == demo.DEMO_USERNAME
        ):
            demo.touch_activity(timezone.now())
        return self.get_response(request)
