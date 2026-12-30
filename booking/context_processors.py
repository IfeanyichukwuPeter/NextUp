from django.conf import settings


def demo(request):
    return {
        "DEMO_MODE": bool(getattr(settings, "DEMO_MODE", False)),
        "DEMO_USERNAME": "demo",
        "DEMO_PASSWORD": "demo12345",
    }
