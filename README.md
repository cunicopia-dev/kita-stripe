# kita-stripe

Stripe payments for micro-SaaS: sell with a **Payment Link** on day one, then
grow into Checkout and the Customer Portal without rewriting anything. One
idempotent webhook handler keeps a tiny Postgres table that answers the only
question the product asks: **is this customer paying?**

Part of [kita](https://github.com/cunicopia-dev/kita) (Keith's Information
Technology Architecture). Extracted from the Profitelligence subscription
Lambda, including the incidents that shaped it.

## What's inside

| Path | What |
|---|---|
| `kita_stripe/` | Framework-agnostic Python core (~1,100 lines with docstrings). Bring a psycopg 3 connection; get back a status code and a JSON body. |
| `schema.sql` | Three idempotent tables: `kita_webhook_claims`, `kita_stripe_subscriptions`, `kita_stripe_disputes`. Schema name is a `__KITA_SCHEMA__` placeholder. |
| `scripts/apply-schema.sh` | Applies `schema.sql` with `psql`, reading `DATABASE_URL` and `KITA_DB_SCHEMA`. |
| `scripts/replay_event.py` | Replay one stuck event. Wrapper over `python -m kita_stripe replay`. |
| `scripts/test-env.sh` | Starts a throwaway Postgres and stripe-mock in Docker for the tests. |
| `examples/fastapi_app.py` | Runnable FastAPI app: webhook, checkout, portal, status. |
| `examples/lambda_function.py` | AWS Lambda behind API Gateway (the Profitelligence shape). |
| `templates/crontab.template` | Cron-box setup: no public endpoint, poll-and-apply every 5 minutes. |
| `tests/` | 45 tests: signatures, idempotency, failed-claim retry, state, runtimes, stripe-mock. |
| `.env.example` | Every env var, as shapes. Never values. |

## The three stages

```
v1  Payment Link + webhook       no checkout code at all          <- start here
v2  Checkout Session + Portal    your own "Upgrade" button
ops replay + reconcile           stuck events, missed webhooks, audits
```

The webhook handler and the state table are the same at every stage. Moving
from v1 to v2 adds two function calls; nothing is migrated.

## v1: sell with a Payment Link

A first product needs no checkout code. Stripe hosts the payment page; the
webhook writes who paid into your database.

**In the Stripe Dashboard (test mode first):**

1. **Create the product.** Product catalog > Add product. Name it. Add a
   recurring price (for example $9/month). Optional: set a lookup key such as
   `pro_monthly` on the price; kita-stripe uses it as the plan name when
   `KITA_STRIPE_PLANS` does not map the price.
2. **Create the Payment Link.** Payment Links > New > pick the price. Under
   After payment, choose "Don't show confirmation page" and redirect to your
   app (for example `https://app.example.com/welcome`). Copy the link
   (`https://buy.stripe.com/...`).
3. **Tie each purchase to a user.** Link logged-in users to
   `https://buy.stripe.com/...?client_reference_id=<your user id>&prefilled_email=<their email>`.
   `client_reference_id` allows letters, digits, `-` and `_`, up to 200
   characters. It comes back on `checkout.session.completed`, and kita-stripe
   stores it. Anonymous buyers still work: look them up by email.
4. **Turn on the no-code Customer Portal.** Settings > Billing > Customer
   portal > activate the login link. Put that link on your account page so
   customers can cancel and update cards without any code from you.

**In your product:**

5. **Create the tables.**
   ```bash
   cp .env.example .env            # fill DATABASE_URL, KITA_DB_SCHEMA
   ./scripts/apply-schema.sh
   ```
6. **Run the webhook.** Pick one runtime (see [Runtimes](#runtimes)):
   the FastAPI app, the Lambda handler, or the cron template if the box has no
   public endpoint.
7. **Point Stripe at it.** Developers > Webhooks > Add endpoint. URL:
   `https://app.example.com/stripe/webhook`. Select exactly these six events:
   ```
   checkout.session.completed      customer.subscription.updated
   customer.subscription.deleted   invoice.payment_succeeded
   charge.dispute.created          charge.dispute.closed
   ```
   Copy the signing secret (`whsec_...`) into `STRIPE_WEBHOOK_SECRET`. Copy
   the secret key (`sk_test_...`) into `STRIPE_SECRET_KEY`: the handler calls
   the API to read the full subscription.
8. **Test it.** Open the Payment Link, pay with `4242 4242 4242 4242`, any
   future date, any CVC. Or locally with the Stripe CLI:
   ```bash
   stripe listen --forward-to localhost:8080/stripe/webhook   # prints a whsec_ for local use
   stripe trigger checkout.session.completed
   ```
9. **Gate features.**
   ```python
   from kita_stripe import StripeConfig, connect, is_paying
   config = StripeConfig()
   with connect(config) as conn:
       if is_paying(conn, config, client_reference_id=user.id):   # or email=...
           ...
   ```

Done. Going live repeats steps 1, 2, 4 and 7 in live mode, with live keys and
the live endpoint's own `whsec_`. Test and live secrets never mix.

## v2: Checkout Sessions and the Customer Portal

Reach for this when the product wants its own "Upgrade" button, trials,
plan switching from inside the app, or a portal link per user.

```python
from kita_stripe import (StripeConfig, Webhook, connect, create_checkout_session,
                         create_portal_session, customer_id_for)

config = StripeConfig()
api = Webhook(config).api            # or StripeApi(config)

with connect(config) as conn:
    customer_id = customer_id_for(conn, config, user.id)   # reuse; never a second customer

session = create_checkout_session(api, config, plan="pro_monthly",
                                  client_reference_id=user.id,
                                  customer_id=customer_id,
                                  customer_email=None if customer_id else user.email,
                                  trial_days=7)
redirect(session["url"])

portal = create_portal_session(api, config, customer_id=customer_id)
redirect(portal["url"])
```

`create_checkout_session` writes `client_reference_id` onto the session
**and** onto the subscription metadata, so every later subscription event
carries your user key. `mode="payment"` sells one-time products; provision
them from a hook (below). Set `KITA_STRIPE_SUCCESS_URL`, `KITA_STRIPE_CANCEL_URL`
and `KITA_STRIPE_PORTAL_RETURN_URL`, or pass the URLs per call.

## The webhook handler

```
raw body + Stripe-Signature
  -> verify signature           bad    -> 400
  -> subscribed type?           no     -> 200 ignored (no claim row)
  -> claim event_id             taken  -> 200 duplicate
  -> handler + hooks + complete, ONE transaction
                                ok     -> 200 processed
                                raises -> rollback, mark failed, on_failure(), 500
```

| Event | What it writes |
|---|---|
| `checkout.session.completed` | Reads the subscription from the API; upserts it with `client_reference_id` and email. `mode=payment`: hooks only. |
| `customer.subscription.updated` | Upserts status, plan, `cancel_at_period_end`, period end. |
| `customer.subscription.deleted` | Same upsert; status becomes `canceled`. |
| `invoice.payment_succeeded` | Re-reads the subscription; stamps `last_paid_at`, amount, invoice. `invoice.paid` is accepted as an alias. |
| `charge.dispute.created` / `.closed` | Upserts `kita_stripe_disputes`, with the customer resolved from the charge. Policy (lock the account? email?) is yours: add a hook. |

**Idempotency: claim before process.** `kita_webhook_claims` has one row per
event. A claim is one atomic `INSERT ... ON CONFLICT DO UPDATE` that succeeds
only for a new event, a `failed` event, or a `processing` claim older than
`KITA_STRIPE_CLAIM_EXPIRY_SECONDS` (a worker that died mid-event). The state
writes, the hooks and `complete()` commit together, so an event is applied
exactly once or not at all. A failure marks the claim `failed` with the error
and returns 500; Stripe's retry (or a replay) re-claims it and `attempts`
counts up.

**Ordering.** Stripe does not deliver events in order. State columns change
only when the incoming `event.created` is at least as new as the last one
applied, so a late `updated` never resurrects a `deleted` subscription.
Identity columns (`client_reference_id`, email) fill in whenever they arrive.

**Paying** means `status IN KITA_STRIPE_PAYING_STATUSES` (default
`active,trialing`). A subscription with `cancel_at_period_end=true` stays
paying until `customer.subscription.deleted` arrives at period end. Add
`past_due` to the list for a dunning grace period.

**Hooks** run after the built-in handler, inside the same transaction:

```python
def grant_seat(ctx):                       # ctx.conn, ctx.event, ctx.obj, ctx.api, ctx.config
    with ctx.conn.cursor() as cur:
        cur.execute("UPDATE app.kita_users SET subscription_tier = 'pro' WHERE user_id = %s",
                    (ctx.obj.get("client_reference_id"),))

wh = Webhook(config,
             hooks={"checkout.session.completed": grant_seat, "*": audit_log},
             on_failure=lambda event, err: page_me(event["id"], err))
```

A hook that raises rolls back the whole event and it retries. Hooks must be
idempotent: a stale-claim reclaim can run one twice.

## Runtimes

The core takes a connection and bytes and returns `(status_code, body)`. It
does not care what serves HTTP.

- **FastAPI:** `uvicorn examples.fastapi_app:app`. Read the body with
  `await request.body()`, never a parsed model: verification needs the exact
  bytes. Replace `current_user()` with your session auth (kita-auth).
- **AWS Lambda:** copy `examples/lambda_function.py`. It handles REST (v1)
  and HTTP API (v2) payloads, base64 bodies and mixed-case headers, and reads
  `userId` from a kita-auth authorizer for the billing routes. Set
  `KITA_STRIPE_SSM_PREFIX=/myapp/stripe/prod` to load `secret-key`,
  `webhook-secret`, `plans` and `database-url` from SSM at cold start. A
  failed event **raises**, so Lambda's `Errors` metric counts it.
- **Plain cron box:** no public endpoint needed. `templates/crontab.template`
  runs `python -m kita_stripe reconcile --since 2h` every 5 minutes. It pulls
  the six event types from `GET /v1/events` (authenticated by the secret key,
  so no signature) and applies them through the same claims table. Latency is
  the cron interval.
- **Anything else:** call `Webhook(config).handle(conn, raw_body, sig_header)`.

## Env shape

| Var | Shape | Default | Notes |
|---|---|---|---|
| `STRIPE_SECRET_KEY` | `sk_test_...` / `sk_live_...` | | **required**. A restricted key works: read on Subscriptions, Charges, Events; write on Checkout Sessions and Portal Sessions. |
| `STRIPE_WEBHOOK_SECRET` | `whsec_...` | | **required** for HTTP runtimes. One per endpoint, per mode. |
| `STRIPE_API_VERSION` | `2026-08-26.dahlia` | SDK's pin | Blank uses the version pinned by stripe-python 15.6.1. |
| `DATABASE_URL` | `postgresql://user:pass@host:5432/db` | | **required** |
| `KITA_DB_SCHEMA` | bare identifier | `app` | Same schema as kita-db. |
| `KITA_STRIPE_PLANS` | JSON `{"price_...":"pro_monthly"}` | `{}` | Unmapped prices still record; plan falls back to `price.lookup_key`. |
| `KITA_STRIPE_SUCCESS_URL` | URL; may contain `{CHECKOUT_SESSION_ID}` | | v2 only |
| `KITA_STRIPE_CANCEL_URL` | URL | | v2 only |
| `KITA_STRIPE_PORTAL_RETURN_URL` | URL | | v2 only |
| `KITA_STRIPE_CLAIM_EXPIRY_SECONDS` | integer | `300` | Longer than your slowest handler plus hooks. |
| `KITA_STRIPE_PAYING_STATUSES` | comma list | `active,trialing` | Add `past_due` for a grace period. |
| `KITA_STRIPE_SSM_PREFIX` | SSM path | | Lambda example only. |

## Reconciling with kita-db

kita-stripe carries its own minimal schema so it works alone. kita-db is
being slimmed, so check its current migrations before composing:

- **`kita_webhook_claims`** is defined in kita-db `migrations/05_api_platform.sql`
  with the same columns. kita-stripe's `schema.sql` creates it only if it is
  missing and then adds one column, `attempts`. It is safe on top of kita-db
  (a test proves it), and kita-db's `cleanup_old_webhook_claims()` still works.
- **`kita_users.billing_customer_id`, `billing_subscription_id`, `subscription_tier`, ...**
  (kita-db `03_users.sql`) are **not** written by kita-stripe.
  `kita_stripe_subscriptions` is the source of truth for billing state. If the
  product keeps the kita-db columns, sync them from a hook (the `grant_seat`
  example above) so both change in one transaction.
- **`kita_subscription_transactions`** (kita-db) is an append-only audit log.
  kita-stripe does not write it; the claims table plus the Stripe Dashboard is
  the audit trail. Add a `"*"` hook if you want the log.
- **kita-affiliate:** call its `record_commission()` from an
  `invoice.payment_succeeded` hook, using the invoice ID as `transaction_id`.
  It is idempotent on that ID.

## Operations

**Where to look first.**
```bash
python -m kita_stripe status evt_123            # claim row: status, attempts, last error
```
```sql
SELECT event_id, event_type, attempts, error_message, claimed_at
  FROM app.kita_webhook_claims WHERE status <> 'completed' ORDER BY claimed_at DESC;
```

**Replay a stuck event.** Stripe retries a failed delivery for about 3 days,
then stops. Fix the cause, then:
```bash
./scripts/replay_event.py evt_123               # fetch from Stripe, process here (needs DATABASE_URL)
./scripts/replay_event.py evt_123 --post https://app.example.com/stripe/webhook   # signed, like Stripe
./scripts/replay_event.py --file evt_123.json   # event JSON copied from the Dashboard
./scripts/replay_event.py evt_123 --force       # re-run an event that already completed
```
Replays are safe to repeat: a completed event returns `duplicate`. The
environment decides the target: `STRIPE_SECRET_KEY` picks the account the
event comes from and `DATABASE_URL` picks where it lands. Check both before
replaying against production. For a Lambda in a VPC, `--post` to its public
URL, or `aws lambda invoke` with an API-Gateway-shaped payload
(`httpMethod`, `path=/stripe/webhook`, `headers.stripe-signature`, `body`),
signing the body with `kita_stripe.sign_payload(body, whsec)`.

**Catch what webhooks missed.** Run a daily audit even when webhooks work:
```bash
python -m kita_stripe reconcile --since 3d --dry-run   # exit 1 + list when anything is not completed
python -m kita_stripe reconcile --since 3d             # apply them
```
Stripe keeps events for 30 days, so the window can reach back that far.

**Alerting.** A failed event logs at ERROR, calls `on_failure(event, error)`,
and returns 500 (the Lambda example raises). Wire `on_failure` to something
that pages you, or put a metric filter on `kita-stripe FAILED` and alarm on
it. A dashboard of `status <> 'completed'` rows older than an hour is the
cheapest monitor there is.

**Rotate the webhook secret.** Dashboard > the endpoint > Roll secret, and
choose an expiry for the old one. Until it expires, Stripe signs with both
secrets, so deploy the new `STRIPE_WEBHOOK_SECRET` any time inside that window.

**Bump stripe-python.** It is pinned (`stripe==15.6.1`) on purpose. To bump:
change `requirements.txt` and `pyproject.toml`, run the full suite against
stripe-mock, read the SDK changelog for `StripeObject` and API-version changes,
then deploy. Never unpin.

**Prune claims.** Completed claims are only needed for dedupe inside Stripe's
retry window. Monthly:
`DELETE FROM app.kita_webhook_claims WHERE status = 'completed' AND claimed_at < now() - interval '90 days';`
(kita-db users: `SELECT app.cleanup_old_webhook_claims(90);`).

## Lessons paid for (Profitelligence, 2026)

- **The stripe-python 15.x trap.** `stripe` was unpinned. A rebuild pulled
  15.x, where `StripeObject` no longer subclasses `dict`, and every `.get()`
  raised `AttributeError: get`. Here: the SDK is pinned, `sdk.py` is the only
  file that touches it, `to_dict()` normalizes every return, and events are
  parsed with `json.loads` after verification. A test asserts the trap still
  exists and that the boundary defuses it.
- **Failures that return 400 are invisible.** The old handler caught every
  exception and returned 400, so Lambda's `Errors` metric stayed at 0 for 11
  days. Here: failures are 500s, logged at ERROR, with an `on_failure` hook.
- **Event names are exact.** The old router matched `charge.disputed.created`.
  The real name is `charge.dispute.created`, so disputes were never handled.
  Here: `SUBSCRIBED_EVENTS` is the single list, and the README tells you to
  select exactly those in the Dashboard.
- **Payload shapes move.** `invoice.subscription` moved under
  `invoice.parent.subscription_details`, and `current_period_end` moved onto
  subscription items. `extract.py` reads both.
- **Claim cleanup was global.** The old claim step deleted every failed claim
  in the table on each delivery. Here: each event re-claims only itself and
  keeps its attempt count and last error.

## Tests

```bash
uv venv && uv pip install -e ".[test]"        # or pip install -e ".[test]"
eval "$(./scripts/test-env.sh up)"            # Docker: postgres:18-alpine + stripe/stripe-mock
pytest                                        # 45 tests
./scripts/test-env.sh down
```

No real keys, no calls to Stripe. Signatures come from stripe-python's own
`WebhookSignature.generate_signature_header`. Webhook tests use a fake API
that returns plain dicts and fails on demand; the real SDK path runs against
stripe-mock. Without Docker, `pytest` still runs the 16 pure tests and skips
the rest.

## What this is not

- Not a pricing page. Stripe hosts the Payment Link and Checkout pages.
- Not metered or usage-based billing, invoicing, tax, or Connect.
- Not in-app purchases. Apple and Google stayed in Profitelligence.
- Not the entitlement model. `is_paying()` answers yes or no, and
  `get_subscription()` gives the plan. Map plans to features in the product.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
If you build on kita-stripe, keep the NOTICE with your copy.

kita-stripe is part of [kita](https://github.com/cunicopia-dev/kita), a kit of small parts for building micro-SaaS.
