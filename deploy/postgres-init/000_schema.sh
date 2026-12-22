#!/bin/sh
# Applies the schema as the database owner on first start: every numbered migration, in order.
# A database created before a later migration gets it by hand (docs/operations.md).
set -e
for f in /parley-migrations/[0-9][0-9][0-9]_*.sql; do
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -f "$f"
done
