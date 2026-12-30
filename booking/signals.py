from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from . import demo


@receiver(user_logged_in)
def reseed_stale_demo_on_login(sender, request, user, **kwargs):
    demo.maybe_reseed_on_login(user)
