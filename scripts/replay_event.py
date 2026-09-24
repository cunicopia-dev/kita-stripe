#!/usr/bin/env python3
"""Replay a stuck Stripe event. Thin wrapper over `python -m kita_stripe replay`.

    ./scripts/replay_event.py evt_123                 # fetch from Stripe, process here
    ./scripts/replay_event.py evt_123 --force         # re-run even if completed
    ./scripts/replay_event.py evt_123 --post https://app.example.com/stripe/webhook
    ./scripts/replay_event.py --file evt_123.json     # offline copy from the Dashboard

Reads STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET, DATABASE_URL, KITA_DB_SCHEMA.
Safe to re-run: the claims table dedupes completed events.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kita_stripe.__main__ import main  # noqa: E402

sys.exit(main(["replay", *sys.argv[1:]]))
