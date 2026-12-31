from django.conf import settings


def demo(request):
    demo_mode = bool(getattr(settings, "DEMO_MODE", False))
    show_toast = False
    if demo_mode and not request.session.get("demo_toast_seen"):
        request.session["demo_toast_seen"] = True
        show_toast = True
    return {
        "DEMO_MODE": demo_mode,
        "DEMO_TOAST": show_toast,
        "DEMO_USERNAME": "demo",
        "DEMO_PASSWORD": "demo12345",
    }
