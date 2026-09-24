"""Operator CLI. Reads the same env as the webhook (.env.example).

    python -m kita_stripe status    evt_123
    python -m kita_stripe replay    evt_123 [--force]           # in-process, needs DATABASE_URL
    python -m kita_stripe replay    evt_123 --post https://app.example.com/stripe/webhook
    python -m kita_stripe replay    --file event.json            # offline: an event saved from the Dashboard
    python -m kita_stripe reconcile --since 24h [--dry-run]      # cron: exit 1 if anything failed or is missing

Replay against production only on purpose: STRIPE_SECRET_KEY decides which
account the event comes from, and DATABASE_URL decides where it lands.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys

from . import connect, ops
from .config import StripeConfig
from .webhook import Webhook


def _seconds(text: str) -> int:
    m = re.fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration {text!r}; use 90s, 30m, 24h, 3d")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m kita_stripe")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", help="show the claim row for an event")
    s.add_argument("event_id")

    r = sub.add_parser("replay", help="re-process one event")
    r.add_argument("event_id", nargs="?")
    r.add_argument("--file", help="read the event JSON from a file instead of the Stripe API")
    r.add_argument("--force", action="store_true", help="release a completed claim and process again")
    r.add_argument("--post", metavar="URL", help="sign and POST to a live endpoint instead of processing here")

    c = sub.add_parser("reconcile", help="process every subscribed event in a window that is not completed")
    c.add_argument("--since", type=_seconds, default=_seconds("24h"))
    c.add_argument("--dry-run", action="store_true", help="report only; exit 1 if anything is missing")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = StripeConfig()
    wh = Webhook(config)

    if args.cmd == "replay" and args.post:
        event = _load_event(args, wh)
        code, body = ops.post_signed(args.post, event, config.webhook_secret)
        print(json.dumps({"status_code": code, "body": body}))
        return 0 if 200 <= code < 300 else 1

    with connect(config) as conn:
        if args.cmd == "status":
            print(json.dumps(ops.claim_status(conn, config, args.event_id), default=str, indent=2))
            return 0
        if args.cmd == "replay":
            result = ops.replay(conn, wh, event=_load_event(args, wh), force=args.force)
            print(json.dumps({"status_code": result.status_code, "outcome": result.outcome, **result.body}))
            return 0 if result.status_code == 200 else 1
        if args.cmd == "reconcile":
            out = ops.reconcile(conn, wh, since_seconds=args.since, dry_run=args.dry_run)
            print(json.dumps({k: len(v) for k, v in out.items()}))
            for key in ("failed", "missing"):
                for event_id in out[key]:
                    print(f"{key}: {event_id}", file=sys.stderr)
            return 1 if out["failed"] or out["missing"] else 0
    return 2


def _load_event(args, wh):
    if args.file:
        with open(args.file) as f:
            return json.load(f)
    if not args.event_id:
        raise SystemExit("pass an event id or --file")
    return wh.api.retrieve_event(args.event_id)


if __name__ == "__main__":
    sys.exit(main())
