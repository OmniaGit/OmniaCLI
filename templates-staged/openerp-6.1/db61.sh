#!/bin/sh
# What the panel does with an Odoo's own commands (odoo db, odoo neutralize, -i), for OpenERP 6.1,
# which has none of them: run in a container of the image built from the Dockerfile beside this
# file, the connection in PG* (its entrypoint's HOST, PORT, USER, PASSWORD).
#
#   db61.sh init <database> <modules> [<language>]   a new database, the modules without demo data
#   db61.sh dump <database> > backup.zip              dump.sql and manifest.json, as Odoo's zip (no
#                                                      filestore: 6.1 keeps the attachments in the database)
#   db61.sh load <database> [--neutralize] < backup.zip
#   db61.sh neutralize <database>
#
# The zip is made and read by the image's Python 2.7 (zipfile); dump.sql is pg_dump's plain SQL,
# read back by psql with ON_ERROR_STOP: a dump that does not load whole leaves the job failed.
set -eu
: "${HOST:=db}" "${PORT:=5432}" "${USER:=odoo}" "${PASSWORD:=odoo}"
export PGHOST="${PGHOST:-$HOST}" PGPORT="${PGPORT:-$PORT}" PGUSER="${PGUSER:-$USER}" PGPASSWORD="${PGPASSWORD:-$PASSWORD}"
action="${1:-}"; db="${2:-}"
case "$db" in
    ""|*[!A-Za-z0-9_.-]*|[!A-Za-z0-9]*) echo "db61.sh: '$db' is not a database name" >&2; exit 2;;
esac
work="$(mktemp -d /tmp/db61-XXXXXX)"
trap 'rm -rf "$work"' EXIT

neutralize() {
    psql -X -q -v ON_ERROR_STOP=1 -d "$1" <<'SQL'
UPDATE ir_cron SET active = false;
-- 6.1's mail servers have no active: each one sent to the staging's catcher instead (invalid:1025),
-- without its user and password, and the neutralization's server first of all
UPDATE ir_mail_server SET smtp_host = 'invalid', smtp_port = 1025, smtp_encryption = 'none',
    smtp_user = NULL, smtp_pass = NULL;
INSERT INTO ir_mail_server (name, smtp_host, smtp_port, smtp_encryption, sequence, smtp_debug)
VALUES ('neutralization - disable emails', 'invalid', 1025, 'none', 0, false);
DO $$BEGIN
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'fetchmail_server' AND column_name = 'active')
THEN UPDATE fetchmail_server SET active = false; END IF;
END$$;
INSERT INTO ir_config_parameter (key, value) SELECT 'database.is_neutralized', 'true'
WHERE NOT EXISTS (SELECT 1 FROM ir_config_parameter WHERE key = 'database.is_neutralized');
SQL
    echo "db61.sh: $1 neutralized (crons and mail servers off, the server invalid:1025 added)" >&2
}

case "$action" in
init)
    modules="${3:-base}"
    createdb -T template0 -E UTF8 "$db"
    exec /opt/openerp/openerp-server -c /etc/odoo/odoo.conf -d "$db" -i "$modules" --without-demo=all \
        --stop-after-init ${4:+--load-language "$4"}
    ;;
dump)
    pg_dump --no-owner -f "$work/dump.sql" "$db"
    psql -X -At -d "$db" -c "SELECT json_build_object('odoo_dump', '1', 'db_name', current_database(),
        'version', '6.1', 'version_info', json_build_array(6, 1, 0, 'final', 0), 'major_version', '6.1',
        'pg_version', current_setting('server_version'),
        'modules', (SELECT json_object_agg(name, latest_version) FROM ir_module_module WHERE state = 'installed'))" \
        > "$work/manifest.json"
    python - "$work" <<'PY'
import os, sys, zipfile
work = sys.argv[1]
with zipfile.ZipFile(os.path.join(work, "backup.zip"), "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
    zf.write(os.path.join(work, "dump.sql"), "dump.sql")
    zf.write(os.path.join(work, "manifest.json"), "manifest.json")
PY
    cat "$work/backup.zip"
    ;;
load)
    cat > "$work/backup.zip"
    python - "$work" <<'PY'
import os, sys, zipfile
work = sys.argv[1]
path = os.path.join(work, "backup.zip")
if not zipfile.is_zipfile(path):
    sys.exit("db61.sh: not a zip: nothing loaded, the database left as it was")
with zipfile.ZipFile(path) as zf:
    if "dump.sql" not in zf.namelist():
        sys.exit("db61.sh: the zip has no dump.sql: nothing loaded")
    zf.extract("dump.sql", work)
PY
    psql -X -q -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$db' AND pid <> pg_backend_pid()" >/dev/null
    dropdb --if-exists "$db"
    createdb -T template0 -E UTF8 "$db"
    # an old server's dump may say default_with_oids, which PostgreSQL 12 and later refuse
    sed -i '/^SET default_with_oids = /d' "$work/dump.sql"
    psql -X -q -v ON_ERROR_STOP=1 -d "$db" -f "$work/dump.sql" >/dev/null
    psql -X -q -d "$db" -c "UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key = 'database.uuid'"
    echo "db61.sh: $db loaded" >&2
    if [ "${3:-}" = "--neutralize" ]; then neutralize "$db"; fi
    ;;
neutralize)
    neutralize "$db"
    ;;
*)
    echo "usage: db61.sh init|dump|load|neutralize <database> ..." >&2; exit 2
    ;;
esac
