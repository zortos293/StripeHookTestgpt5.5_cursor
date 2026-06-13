# Stripe to Discord Webhook

Small FastAPI service that verifies Stripe webhook signatures, stores every verified event in SQLite, and forwards a concise notification to Discord.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Set the required environment variables:

```powershell
$env:STRIPE_WEBHOOK_SECRET = "whsec_..."
$env:DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/..."
$env:DATABASE_PATH = "stripe_events.db"
```

`DATABASE_PATH` is optional and defaults to `stripe_events.db`.

## Run

```powershell
uvicorn main:app --reload
```

The webhook endpoint is:

```text
POST /stripe/webhook
```

## Test With Stripe CLI

```powershell
stripe listen --forward-to localhost:8000/stripe/webhook
stripe trigger payment_intent.succeeded
stripe trigger payment_intent.payment_failed
```

Use the `whsec_...` value printed by `stripe listen` as `STRIPE_WEBHOOK_SECRET`.

## Behavior

- Invalid payloads or invalid Stripe signatures return `400`.
- Verified events are inserted into SQLite before Discord delivery is attempted.
- `stripe_event_id` is unique, so Stripe retries do not create duplicate rows.
- Duplicate events return `200` without sending another Discord notification.
- Discord failures are recorded in SQLite and still return `200` to Stripe.
