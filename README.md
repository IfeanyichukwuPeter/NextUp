# NextUp

NextUp is a small salon booking and front-desk app for a single salon. Staff use it to see the day's schedule, book customers into open slots, take deposits, manage cancellations and refunds, handle a cancellation waitlist, and send appointment reminders. It is designed to be safe to show publicly in a controlled demo mode and straightforward to deploy on Vercel with PostgreSQL.

## Problem

Salons often manage bookings in notebooks or chat messages. That makes it easy to double-book a stylist, lose track of who paid a deposit, forget to refund a late payment, or leave a customer waiting for a cancellation that was never offered. NextUp keeps those workflows in one auditable place:

- A slot cannot be held twice for the same staff member.
- A deposit is either pending, paid, needing a refund, or refunded.
- Cancelling an appointment frees the slot and offers it to the waitlist automatically.
- Due reminders are tracked so a second run cannot send the same reminder twice.
- Demo data is clearly labelled and cannot be seeded unless demo mode is explicitly enabled.

## Features

- **Front desk schedule** by local (Africa/Lagos) day, with confirmed, completed, no-show, and active held appointments.
- **New booking flow** with service, staff, day, 30-minute slot grid, customer details, and deposit method.
- **Deposits** in kobo/naira with exact money handling and cash or online payment states.
- **Payment links** with a fake test-payment endpoint when `FAKE_PAYMENTS_ENABLED=True`.
- **Refunds** queue for payments that arrive after a slot has expired or been taken.
- **Cancellations and refund decisions** from the schedule.
- **Waitlist** with FIFO offers, public claim/decline links, and automatic expiry.
- **Appointment reminders** 24 hours and 2 hours before a confirmed appointment.
- **Combined jobs command** (`run_jobs`) for waitlist expiry and reminders.
- **Demo mode** with a public landing page, one-click demo entry, suggested actions, and automatic idle reseeding.
- **PostgreSQL or SQLite**: SQLite is the local default; set `DATABASE_URL` to use PostgreSQL.
- **Vercel-ready settings**: `STATIC_ROOT`, proxy SSL header, secure cookies, and env-based configuration.

## Screenshots

Screenshots live in [`screenshots/`](screenshots/). Add PNG files for the login page, day schedule, booking slots, payment receipt, and waitlist/offer page there when publishing the repository; the folder is kept in git with a `.gitkeep` file.

## How double-booking is prevented

Every operation that checks whether a slot is free and then writes to the database runs in one transaction and first locks the relevant `Staff` row with `select_for_update()`:

- `create_hold()` locks staff before checking overlap and creating a held appointment.
- `mark_paid()` locks staff before re-checking the slot and confirming (or flagging for refund) a late payment.
- Waitlist offer paths lock staff before checking fit and creating an offered hold/payment. Expiring and claiming offers also lock the offer, appointment, and waitlist entry rows and re-check their states.

On PostgreSQL, `select_for_update()` takes a row lock, so a competing request for the same staff member waits and then sees the committed appointment. On SQLite, `select_for_update()` is a no-op, but the local database uses `transaction_mode="IMMEDIATE"` so write transactions serialize. The setting is applied only to SQLite; PostgreSQL uses row locks instead.

Reminder sending claims each due reminder atomically by locking the reminder row and marking it in flight before sending outside the transaction, so two concurrent job runs cannot send it twice. Expired offer processing similarly locks staff rows first, claims each expired offer row with `select_for_update()`, and re-checks expiry and appointment status before writing.

A two-thread double-booking test using `TransactionTestCase` is included; it is skipped on SQLite and runs when the test database is PostgreSQL.

## How the waitlist works

1. A customer is added to the waitlist with a service, preferred date, and optionally a staff member (`Anyone` allows any staff).
2. When an appointment is cancelled, or an unpaid hold/offer expires, the freed slot is matched against `WAITING` entries for the same local date and staff (or `Anyone`), oldest first.
3. The first entry whose service fits before closing and into the free gap gets a `WaitlistOffer`: a short-lived `HELD` appointment and, when the service requires a deposit, a pending online payment.
4. The offer link is public and token-based. It never shows the customer's name, phone, or staff name. The customer can claim or decline it until it expires (`OFFER_MINUTES`, default 15).
5. Claiming a zero-deposit offer confirms the appointment immediately. For a deposit offer, claiming opens the payment page; paying confirms it and marks the entry `BOOKED`.
6. Expired or declined offers release the entry and offer the slot to the next matching waiting customer. Processed jobs can be run with `python manage.py process_waitlist` or `python manage.py run_jobs`.

## What is fake

- **Payments**: there is no real payment provider integration. No card is charged and no Paystack call is made. With `FAKE_PAYMENTS_ENABLED=True`, the `/pay/<reference>/fake/` POST route simulates a successful provider callback through the real payment service. With it disabled (the default), the pay page explains that online payment is unavailable and asks the customer to pay at the salon.
- **SMS/reminders**: `booking.messaging.send()` prints the message to the server console. No SMS is actually delivered. Waitlist offer notices and appointment reminders use this same console sender.
- **Demo data**: `DEMO_MODE=True` creates made-up customers, appointments, and a demo user. Logged-out visitors see a demo landing page with prefilled demo login details and a short CSS-only toast. The demo resets on entry after 10 minutes without demo-user activity, and **Run reminders and waitlist** lives under **Demo tools** at the bottom of the waitlist page. Never enable demo mode on a real salon database.

## Local setup

Python 3.12+ is recommended. SQLite is used by default when `DATABASE_URL` is unset.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env: set SECRET_KEY. For local debugging you may set DEBUG=True;
# leave FAKE_PAYMENTS_ENABLED=True only if you want the fake pay button.
# Leave DATABASE_URL commented out to use SQLite (db.sqlite3).

python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

To try the public demo locally, set these in `.env` (or the shell):

```bash
DEBUG=True
FAKE_PAYMENTS_ENABLED=True
DEMO_MODE=True
```

Then seed the demo dataset (this refuses to run unless `DEMO_MODE=True`):

```bash
python manage.py seed_demo --reset
```

The demo login is `demo` / `demo12345`. The demo user is not staff and cannot open `/admin/`. Visiting `/` while logged out shows the demo landing page; **Try the demo** logs in as the demo user. The login form is prefilled with the demo details in demo mode. Logging in as the demo user, including **Try the demo**, reseeds the dataset if there has been no demo-user activity for 10 minutes.

Useful commands:

```bash
python manage.py run_jobs          # expire offers/holds, then send due reminders
python manage.py process_waitlist
python manage.py send_reminders
python manage.py test
```

### Environment variables

Copy `.env.example` to `.env`. Real environment variables always take priority over `.env` via `python-dotenv`.

| Variable | Default | Notes |
| --- | --- | --- |
| `SECRET_KEY` | none | Required when `DEBUG=False`. |
| `DEBUG` | `False` | Set `True` only for local development. |
| `FAKE_PAYMENTS_ENABLED` | `False` | Independent of `DEBUG`; enables the fake pay endpoint. |
| `DEMO_MODE` | `False` | Enables the demo landing, prefilled toast/login, waitlist demo tools, activity tracking, and allows `seed_demo`. |
| `ALLOWED_HOSTS` | empty | Comma-separated host names. |
| `CSRF_TRUSTED_ORIGINS` | empty | Comma-separated origins including scheme, e.g. `https://app.example.com`. |
| `DATABASE_URL` | unset | When set, parsed with `dj-database-url` and PostgreSQL (`psycopg[binary]`) is used. Otherwise SQLite. |
| `SALON_NAME` | `Spapal Salon` | Used in reminder messages. |
| `SALON_PHONE` | `+2348000000000` | Used in reminder messages. |

When `DEBUG=False`, settings also enable `SECURE_PROXY_SSL_HEADER`, secure session cookies, secure CSRF cookies, and `STATIC_ROOT = base/staticfiles`.

## Deploying to Vercel with PostgreSQL

1. **Create a PostgreSQL database** (Vercel Postgres/Neon or another provider) and copy its connection string, e.g. `postgres://user:password@host:5432/dbname?sslmode=require`.
2. **Import the repository into Vercel.** Vercel detects Django via `manage.py` and the WSGI entrypoint in `config/wsgi.py`. The included `vercel.json` configures the function duration. `STATIC_ROOT` is set so Vercel can collect and serve static files.
3. **Set environment variables** in the Vercel project (Production and Preview as needed):
   - `SECRET_KEY` — a long random value
   - `DEBUG=False`
   - `FAKE_PAYMENTS_ENABLED=False`
   - `DEMO_MODE=False` (or `True` only for a public demo deployment)
   - `DATABASE_URL` — the PostgreSQL connection string
   - `ALLOWED_HOSTS` — your production domain and Vercel domains, e.g. `your-app.vercel.app,.vercel.app`
   - `CSRF_TRUSTED_ORIGINS` — full origins, e.g. `https://your-app.vercel.app`
4. **Deploy** from the Vercel dashboard or with `vercel --prod`.
5. **Run database migrations** against the production database from your machine (or a one-off build/CI step) with the production `DATABASE_URL`:

   ```bash
   DATABASE_URL="postgres://..." python manage.py migrate
   DATABASE_URL="postgres://..." python manage.py createsuperuser
   ```

   Choose a strong admin password; this is the front-desk/admin account, separate from the demo user.
6. **Verify** the deployment: visit `/accounts/login/`, sign in, create a test booking, and confirm `/static/booking/app.css` loads. For a demo deployment, set `DEMO_MODE=True`, deploy, then run `DATABASE_URL="postgres://..." python manage.py seed_demo --reset`. Keep demo mode off for real salons.

Scheduled jobs on Vercel can be run externally (for example a cron job or scheduled HTTP trigger invoking `python manage.py run_jobs` with the production environment) or locally/CI against the production `DATABASE_URL`. Locally scheduled jobs are not required for the app to serve bookings, but reminders and expired offers advance when `run_jobs` or the individual commands run.
