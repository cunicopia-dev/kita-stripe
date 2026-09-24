#!/usr/bin/env bash
# Apply the kita-stripe schema. Reads DATABASE_URL and KITA_DB_SCHEMA from env.
# Idempotent: safe to re-run, safe on a database that already has kita-db.
set -euo pipefail

: "${DATABASE_URL:?DATABASE_URL must be set}"
SCHEMA="${KITA_DB_SCHEMA:-app}"
if [[ ! "$SCHEMA" =~ ^[a-z_][a-z0-9_]*$ ]]; then
  echo "KITA_DB_SCHEMA must be a bare lowercase identifier, got: $SCHEMA" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
{
  echo "CREATE SCHEMA IF NOT EXISTS ${SCHEMA};"
  sed "s/__KITA_SCHEMA__/${SCHEMA}/g" "${SCRIPT_DIR}/../schema.sql"
} | psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q

echo "kita-stripe schema applied to \"${SCHEMA}\""
