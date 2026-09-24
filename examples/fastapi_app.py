"""Runnable FastAPI wiring for kita-stripe.

    pip install -e ".[fastapi]"      # or: pip install -r requirements.txt fastapi uvicorn
    uvicorn examples.fastapi_app:app --port 8080

Routes:
    POST /stripe/webhook     Stripe calls this. Public. Signature-verified.
    POST /billing/checkout   {"plan": "pro_monthly"} -> {"url": ...}   (Checkout stage)
    POST /billing/portal     -> {"url": ...}                           (Checkout stage)
    GET  /billing/status     -> {"paying": bool, "subscription": {...}}

Auth: current_user() is a placeholder. Replace it with your session auth
(kita-auth). Only /stripe/webhook is public, and it trusts the signature.
One connection per request keeps the example small; use a psycopg_pool
ConnectionPool in production.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from kita_stripe import (StripeConfig, Webhook, connect, create_checkout_session,  # noqa: E402
                         create_portal_session, customer_id_for, get_subscription)

config = StripeConfig()
webhook = Webhook(config)  # add hooks={...} and on_failure=... here
app = FastAPI(title="kita-stripe example")


def current_user(request: Request) -> dict:
    """PLACEHOLDER. Return {"id": ..., "email": ...} from your session."""
    user_id = request.headers.get("x-demo-user-id")
    if not user_id:
        raise HTTPException(status_code=401, detail="unauthenticated")
    return {"id": user_id, "email": request.headers.get("x-demo-user-email")}


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    raw = await request.body()  # the RAW bytes: never re-serialize before verifying
    with connect(config) as conn:
        result = webhook.handle(conn, raw, request.headers.get("stripe-signature"))
    return JSONResponse(result.body, status_code=result.status_code)


@app.post("/billing/checkout")
async def billing_checkout(request: Request):
    user = current_user(request)
    body = await request.json()
    with connect(config) as conn:
        customer_id = customer_id_for(conn, config, user["id"])  # reuse an existing customer
    session = create_checkout_session(
        webhook.api, config,
        plan=body.get("plan"), price_id=body.get("price_id"),
        client_reference_id=user["id"],
        customer_id=customer_id,
        customer_email=None if customer_id else user.get("email"),
    )
    return {"url": session["url"]}


@app.post("/billing/portal")
async def billing_portal(request: Request):
    user = current_user(request)
    with connect(config) as conn:
        customer_id = customer_id_for(conn, config, user["id"])
    if not customer_id:
        raise HTTPException(status_code=404, detail="no Stripe customer for this user")
    session = create_portal_session(webhook.api, config, customer_id=customer_id)
    return {"url": session["url"]}


@app.get("/billing/status")
async def billing_status(request: Request):
    user = current_user(request)
    with connect(config) as conn:
        sub = get_subscription(conn, config, client_reference_id=user["id"])
    paying = bool(sub and sub["status"] in config.paying_statuses)
    return {"paying": paying, "subscription": sub and {
        k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in sub.items()}}
