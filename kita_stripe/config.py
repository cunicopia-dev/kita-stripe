"""Configuration for kita-stripe. Everything comes from the environment.

Shapes only. Never commit values. See .env.example.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _plans_from_env() -> Dict[str, str]:
    raw = _env("KITA_STRIPE_PLANS", "").strip()
    if not raw:
        return {}
    plans = json.loads(raw)
    if not isinstance(plans, dict):
        raise ValueError("KITA_STRIPE_PLANS must be a JSON object of price_id -> plan")
    return {str(k): str(v) for k, v in plans.items()}


def _statuses_from_env() -> Tuple[str, ...]:
    raw = _env("KITA_STRIPE_PAYING_STATUSES", "active,trialing")
    return tuple(s.strip() for s in raw.split(",") if s.strip())


@dataclass
class StripeConfig:
    secret_key: str = field(default_factory=lambda: _env("STRIPE_SECRET_KEY"))
    webhook_secret: str = field(default_factory=lambda: _env("STRIPE_WEBHOOK_SECRET"))
    # None = the version pinned by the installed stripe-python.
    api_version: Optional[str] = field(default_factory=lambda: _env("STRIPE_API_VERSION") or None)

    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))
    db_schema: str = field(default_factory=lambda: _env("KITA_DB_SCHEMA", "app"))

    # price_id -> plan name. Unmapped prices fall back to price.lookup_key.
    plans: Dict[str, str] = field(default_factory=_plans_from_env)

    success_url: str = field(default_factory=lambda: _env("KITA_STRIPE_SUCCESS_URL"))
    cancel_url: str = field(default_factory=lambda: _env("KITA_STRIPE_CANCEL_URL"))
    portal_return_url: str = field(default_factory=lambda: _env("KITA_STRIPE_PORTAL_RETURN_URL"))

    claim_expiry_seconds: int = field(
        default_factory=lambda: int(_env("KITA_STRIPE_CLAIM_EXPIRY_SECONDS", "300"))
    )
    paying_statuses: Tuple[str, ...] = field(default_factory=_statuses_from_env)
    # Seconds of clock skew allowed on the Stripe-Signature timestamp.
    signature_tolerance: int = 300

    def __post_init__(self) -> None:
        if not _IDENT.match(self.db_schema):
            raise ValueError(f"KITA_DB_SCHEMA must be a bare lowercase identifier, got {self.db_schema!r}")

    def table(self, name: str) -> str:
        """Schema-qualified table name. db_schema is validated in __post_init__."""
        return f"{self.db_schema}.{name}"

    def price_for_plan(self, plan: str) -> str:
        for price_id, name in self.plans.items():
            if name == plan:
                return price_id
        raise KeyError(f"no price in KITA_STRIPE_PLANS maps to plan {plan!r}")
