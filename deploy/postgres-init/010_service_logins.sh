#!/bin/sh
# Login roles. The API runs as parley_service (member of parley_app: SELECT and INSERT
# on evidence tables, no UPDATE or DELETE). Privacy deletion uses parley_admin_login.
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE ROLE parley_service LOGIN PASSWORD '${PARLEY_SERVICE_PASSWORD}' IN ROLE parley_app;
CREATE ROLE parley_admin_login LOGIN PASSWORD '${PARLEY_ADMIN_DB_PASSWORD}' IN ROLE parley_admin;
SQL
