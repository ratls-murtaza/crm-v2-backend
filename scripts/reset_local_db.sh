#!/usr/bin/env bash
# Recreate the local test database and apply every migration (used by tests).
set -euo pipefail
PGHOST=${PGHOST:-/tmp}; PGPORT=${PGPORT:-5433}; PGUSER=${PGUSER:-postgres}; DB=${DB:-crm}
P="psql -h $PGHOST -p $PGPORT -U $PGUSER -v ON_ERROR_STOP=1 -q"
$P -c "DROP DATABASE IF EXISTS $DB" -c "CREATE DATABASE $DB" >/dev/null
$P -c "DO \$\$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='app_runtime') THEN CREATE ROLE app_runtime LOGIN PASSWORD 'local'; END IF; END\$\$" >/dev/null
for f in "$(dirname "$0")"/../src/migrator/migrations/*.sql; do
  $P -d $DB -1 -f "$f" >/dev/null
done
echo "migrated $DB"
