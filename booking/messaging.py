"""Simple messaging interface.

Only a console sender is implemented for now. A real SMS provider can replace
``send`` later without changing the waitlist code.
"""


def send(phone, text):
    """Send an SMS. The console sender prints the message locally."""
    print(f"SMS to {phone}: {text}")
