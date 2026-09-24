#!/usr/bin/env bash
# Start a throwaway Postgres and stripe-mock for the test suite. No real keys,
# no network calls to Stripe. Prints the env vars to export.
#
#   eval "$(./scripts/test-env.sh up)"   # start + export
#   pytest
#   ./scripts/test-env.sh down
set -euo pipefail

PG=kita-stripe-test-pg
MOCK=kita-stripe-test-mock
PG_PORT="${KITA_STRIPE_TEST_PG_PORT:-55439}"
MOCK_PORT="${KITA_STRIPE_TEST_MOCK_PORT:-12111}"

case "${1:-up}" in
  up)
    docker inspect "$PG" >/dev/null 2>&1 || docker run -d --rm --name "$PG" \
      -e POSTGRES_PASSWORD=test -e POSTGRES_DB=kita_stripe_test \
      -p "127.0.0.1:${PG_PORT}:5432" postgres:18-alpine >/dev/null
    docker inspect "$MOCK" >/dev/null 2>&1 || docker run -d --rm --name "$MOCK" \
      -p "127.0.0.1:${MOCK_PORT}:12111" stripe/stripe-mock:latest >/dev/null
    for _ in $(seq 1 30); do
      docker exec "$PG" pg_isready -U postgres -q && break
      sleep 1
    done
    echo "export KITA_STRIPE_TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:${PG_PORT}/kita_stripe_test"
    echo "export STRIPE_MOCK_URL=http://127.0.0.1:${MOCK_PORT}"
    ;;
  down)
    docker rm -f "$PG" "$MOCK" >/dev/null 2>&1 || true
    ;;
  *)
    echo "usage: $0 [up|down]" >&2; exit 1 ;;
esac
