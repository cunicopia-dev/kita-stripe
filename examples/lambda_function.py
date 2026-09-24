"""AWS Lambda handler for kita-stripe: the Profitelligence shape, generalized.

API Gateway (REST v1 or HTTP API v2) proxy integration -> this function.
Handler: examples.lambda_function.lambda_handler  (copy it into your product).

Routes (path suffix match, so a /v1 stage prefix is fine):
    POST .../stripe/webhook    public; signature-verified
    POST .../billing/checkout  needs the authorizer's userId (kita-auth)
    POST .../billing/portal    needs the authorizer's userId (kita-auth)

Secrets: set KITA_STRIPE_SSM_PREFIX (e.g. /myapp/stripe/prod) and store
secret-key, webhook-secret, plans (JSON) and database-url under it as
SecureString parameters. They load once per cold start. Without the prefix,
plain Lambda env vars are used.

Two Lambda gotchas this file handles:
- API Gateway may base64-encode the body (isBase64Encoded). Decode it to the
  exact bytes before verifying, or every signature fails.
- Header names arrive in any case. Look up stripe-signature case-insensitively.
"""
import base64
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kita_stripe import (StripeConfig, Webhook, connect, create_checkout_session,  # noqa: E402
                         create_portal_session, customer_id_for)

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger("kita_stripe.lambda")

_SSM_KEYS = {
    "secret-key": "STRIPE_SECRET_KEY",
    "webhook-secret": "STRIPE_WEBHOOK_SECRET",
    "plans": "KITA_STRIPE_PLANS",
    "database-url": "DATABASE_URL",
}
_state = {}


def _load_ssm_into_env() -> None:
    prefix = os.environ.get("KITA_STRIPE_SSM_PREFIX", "").rstrip("/")
    if not prefix:
        return
    import boto3  # in the Lambda runtime already
    from botocore.config import Config

    ssm = boto3.client("ssm", config=Config(connect_timeout=2, read_timeout=2, retries={"max_attempts": 2}))
    names = [f"{prefix}/{k}" for k in _SSM_KEYS]
    resp = ssm.get_parameters(Names=names, WithDecryption=True)
    for p in resp["Parameters"]:
        os.environ[_SSM_KEYS[p["Name"].rsplit("/", 1)[1]]] = p["Value"]
    if resp.get("InvalidParameters"):
        log.warning("SSM parameters not found: %s", resp["InvalidParameters"])


def _webhook() -> Webhook:
    if "webhook" not in _state:
        _load_ssm_into_env()
        _state["webhook"] = Webhook(StripeConfig(), on_failure=_alert)
    return _state["webhook"]


def _conn():
    """One connection per warm container; reopened if it died."""
    conn = _state.get("conn")
    if conn is None or conn.closed or conn.broken:
        conn = _state["conn"] = connect(_webhook().config)
    return conn


def _alert(event, error) -> None:
    # Log at ERROR so a CloudWatch metric filter on "kita-stripe FAILED" can alarm.
    # Swap in SES/SNS/Slack here. Never let the alert path raise.
    log.error("kita-stripe FAILED event=%s type=%s error=%s", event.get("id"), event.get("type"), error)


def _response(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body, default=str)}


def _raw_body(event: dict) -> bytes:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return body.encode("utf-8")


def _header(event: dict, name: str):
    for k, v in (event.get("headers") or {}).items():
        if k.lower() == name:
            return v
    return None


def _user_id(event: dict):
    ctx = (event.get("requestContext") or {}).get("authorizer") or {}
    ctx = ctx.get("lambda", ctx)  # HTTP API v2 nests Lambda-authorizer context under "lambda"
    return ctx.get("userId")


def lambda_handler(event, context=None):
    path = event.get("rawPath") or event.get("path") or ""
    method = event.get("httpMethod") or (event.get("requestContext") or {}).get("http", {}).get("method")
    wh = _webhook()

    if method == "POST" and path.endswith("/stripe/webhook"):
        conn = _conn()
        result = wh.handle(conn, _raw_body(event), _header(event, "stripe-signature"))
        if result.status_code >= 500:
            # Raise instead of returning so Lambda's Errors metric counts it.
            # API Gateway turns this into a 502; Stripe retries any non-2xx.
            raise RuntimeError(f"stripe webhook failed: {result.body}")
        return _response(result.status_code, result.body)

    if method == "POST" and path.endswith(("/billing/checkout", "/billing/portal")):
        user_id = _user_id(event)
        if not user_id:
            return _response(401, {"error": "unauthenticated"})
        customer_id = customer_id_for(_conn(), wh.config, user_id)
        _conn().rollback()
        if path.endswith("/billing/portal"):
            if not customer_id:
                return _response(404, {"error": "no Stripe customer for this user"})
            return _response(200, {"url": create_portal_session(wh.api, wh.config, customer_id=customer_id)["url"]})
        body = json.loads(_raw_body(event) or b"{}")
        session = create_checkout_session(wh.api, wh.config, plan=body.get("plan"), price_id=body.get("price_id"),
                                          client_reference_id=user_id, customer_id=customer_id)
        return _response(200, {"url": session["url"]})

    return _response(404, {"error": f"no route for {method} {path}"})
