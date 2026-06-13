import json
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import stripe
from fastapi import FastAPI, HTTPException, Request
from stripe.error import SignatureVerificationError


DATABASE_PATH = os.getenv("DATABASE_PATH", "stripe_events.db")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")


CREATE_EVENTS_TABLE = """
CREATE TABLE IF NOT EXISTS stripe_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stripe_event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    stripe_created INTEGER,
    payload_json TEXT NOT NULL,
    discord_status TEXT NOT NULL DEFAULT 'pending',
    discord_response_status INTEGER,
    discord_error TEXT,
    received_at TEXT NOT NULL,
    processed_at TEXT,
    discord_sent_at TEXT,
    updated_at TEXT NOT NULL
);
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(DATABASE_PATH)
    yield


app = FastAPI(title="Stripe to Discord Webhook", lifespan=lifespan)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def init_db(database_path: str) -> None:
    with sqlite3.connect(database_path) as conn:
        conn.execute(CREATE_EVENTS_TABLE)
        conn.commit()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def stripe_event_to_dict(event: Any) -> dict[str, Any]:
    if hasattr(event, "to_dict_recursive"):
        return event.to_dict_recursive()
    return dict(event)


def insert_event(conn: sqlite3.Connection, event: dict[str, Any], payload_json: str) -> bool:
    now = utc_now()
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO stripe_events (
            stripe_event_id,
            event_type,
            stripe_created,
            payload_json,
            discord_status,
            received_at,
            updated_at
        )
        VALUES (?, ?, ?, ?, 'pending', ?, ?)
        """,
        (
            event["id"],
            event["type"],
            event.get("created"),
            payload_json,
            now,
            now,
        ),
    )
    conn.commit()
    return cursor.rowcount == 1


def update_discord_status(
    conn: sqlite3.Connection,
    stripe_event_id: str,
    status: str,
    response_status: int | None = None,
    error: str | None = None,
) -> None:
    now = utc_now()
    conn.execute(
        """
        UPDATE stripe_events
        SET discord_status = ?,
            discord_response_status = ?,
            discord_error = ?,
            processed_at = ?,
            discord_sent_at = CASE WHEN ? = 'success' THEN ? ELSE discord_sent_at END,
            updated_at = ?
        WHERE stripe_event_id = ?
        """,
        (
            status,
            response_status,
            error,
            now,
            status,
            now,
            now,
            stripe_event_id,
        ),
    )
    conn.commit()


def format_created_time(created: int | None) -> str:
    if created is None:
        return "unknown"
    return datetime.fromtimestamp(created, UTC).isoformat()


def format_amount(amount: Any, currency: Any) -> str | None:
    if amount is None:
        return None

    try:
        value = int(amount) / 100
    except (TypeError, ValueError):
        return str(amount)

    if currency:
        return f"{value:.2f} {str(currency).upper()}"
    return f"{value:.2f}"


def first_present(data: dict[str, Any], keys: list[str]) -> tuple[str, Any] | None:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return key, value
    return None


def build_discord_payload(event: dict[str, Any]) -> dict[str, Any]:
    event_type = event["type"]
    event_id = event["id"]
    created = event.get("created")
    stripe_object = event.get("data", {}).get("object", {})
    object_type = stripe_object.get("object", "unknown")
    currency = stripe_object.get("currency")

    fields: list[dict[str, str | bool]] = [
        {"name": "Event Type", "value": event_type, "inline": True},
        {"name": "Event ID", "value": event_id, "inline": False},
        {"name": "Object Type", "value": object_type, "inline": True},
        {"name": "Created", "value": format_created_time(created), "inline": True},
    ]

    amount_field = first_present(
        stripe_object,
        ["amount_received", "amount_paid", "amount_due", "amount", "amount_total"],
    )
    if amount_field:
        key, amount = amount_field
        formatted = format_amount(amount, currency)
        if formatted:
            fields.append({"name": key, "value": formatted, "inline": True})

    for key in ["customer", "payment_intent", "charge", "invoice", "subscription", "status"]:
        value = stripe_object.get(key)
        if value not in (None, ""):
            fields.append({"name": key, "value": str(value), "inline": True})

    return {
        "content": "Verified Stripe webhook event received.",
        "embeds": [
            {
                "title": f"Stripe: {event_type}",
                "color": 0x635BFF,
                "fields": fields[:12],
                "timestamp": datetime.now(UTC).isoformat(),
            }
        ],
    }


async def send_discord_notification(event: dict[str, Any]) -> tuple[bool, int | None, str | None]:
    if not DISCORD_WEBHOOK_URL:
        return False, None, "DISCORD_WEBHOOK_URL is not configured"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(DISCORD_WEBHOOK_URL, json=build_discord_payload(event))
            response.raise_for_status()
            return True, response.status_code, None
    except httpx.HTTPStatusError as exc:
        return False, exc.response.status_code, exc.response.text[:500]
    except httpx.HTTPError as exc:
        return False, None, str(exc)


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request) -> dict[str, Any]:
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="STRIPE_WEBHOOK_SECRET is not configured")

    payload = await request.body()
    signature = request.headers.get("Stripe-Signature")
    if not signature:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header")

    try:
        stripe_event = stripe.Webhook.construct_event(
            payload=payload,
            sig_header=signature,
            secret=STRIPE_WEBHOOK_SECRET,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid payload") from exc
    except SignatureVerificationError as exc:
        raise HTTPException(status_code=400, detail="Invalid signature") from exc

    event = stripe_event_to_dict(stripe_event)
    payload_json = json.dumps(event, separators=(",", ":"), sort_keys=True)

    with get_connection() as conn:
        inserted = insert_event(conn, event, payload_json)
        if not inserted:
            return {"received": True, "duplicate": True}

        success, response_status, error = await send_discord_notification(event)
        update_discord_status(
            conn=conn,
            stripe_event_id=event["id"],
            status="success" if success else "failed",
            response_status=response_status,
            error=error,
        )

    return {"received": True}
