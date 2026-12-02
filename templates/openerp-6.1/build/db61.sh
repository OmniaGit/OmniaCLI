#!/bin/sh
# What the panel does with an Odoo's own commands (odoo db, odoo neutralize, -i), for OpenERP 6.1,
# which has none of them: /usr/local/bin/db61 in the image built from this folder (the root helper's
# compose-helper runs it there), the connection in PG* (its entrypoint's HOST, PORT, USER, PASSWORD).
#
#   db61 init <database> <modules> [<language>]   a new database, the modules without demo data
#   db61 dump <database> > backup.zip              dump.sql and manifest.json, as Odoo's zip (no
#                                                   filestore: 6.1 keeps the attachments in the database)
#   db61 load <database> [--neutralize] < backup.zip
#   db61 neutralize <database>
#   db61 verify < backup.zip                       the zip loaded into a database of its own, neutralized,
#                                                   read (OMNIACLI-VERIFY <json>), dropped
#   db61 start                                     before OpenERP starts (the image's entrypoint): the
#                                                   database of odoo.conf's db_name, when neutralized
#                                                   (database.is_neutralized), its crons and mail servers
#                                                   neutralized again; one that cannot be does not start
#
# The zip is made and read by the image's Python 2.7 (zipfile); dump.sql is pg_dump's plain SQL,
# read back by psql with ON_ERROR_STOP: a dump that does not load whole leaves the job failed. A
# load whose neutralization fails drops the copy: one that is not neutralized is never kept.
set -eu
: "${HOST:=db}" "${PORT:=5432}" "${USER:=odoo}" "${PASSWORD:=odoo}"
export PGHOST="${PGHOST:-$HOST}" PGPORT="${PGPORT:-$PORT}" PGUSER="${PGUSER:-$USER}" PGPASSWORD="${PGPASSWORD:-$PASSWORD}"
action="${1:-}"
if [ "$action" = verify ]; then
    db="${OMNIACLI_VERIFY:-omniacli_verify_}$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
elif [ "$action" = start ]; then
    db="$(sed -n 's/^db_name *= *//p' "${OPENERP_CONF:-/etc/odoo/odoo.conf}" | head -n 1)"
    # no database named in odoo.conf: nothing kept neutralized
    [ -n "$db" ] || exit 0
else
    db="${2:-}"
fi
case "$db" in
    ""|*[!A-Za-z0-9_.-]*|[!A-Za-z0-9]*) echo "db61: '$db' is not a database name" >&2; exit 2;;
esac
work="$(mktemp -d /tmp/db61-XXXXXX)"
trap 'rm -rf "$work"' EXIT

crons_and_mail() {
    # what an update of modules in OpenERP writes again from their data (crons active, mail servers): of
    # neutralize, and of every start of a neutralized database
    cat <<'SQL'
UPDATE ir_cron SET active = false WHERE active;
-- 6.1's mail servers have no active: each one sent to the staging's catcher instead (invalid:1025),
-- without its user and password, and the neutralization's server first of all, once
UPDATE ir_mail_server SET smtp_host = 'invalid', smtp_port = 1025, smtp_encryption = 'none',
    smtp_user = NULL, smtp_pass = NULL;
INSERT INTO ir_mail_server (name, smtp_host, smtp_port, smtp_encryption, sequence, smtp_debug)
SELECT 'neutralization - disable emails', 'invalid', 1025, 'none', 0, false
WHERE NOT EXISTS (SELECT 1 FROM ir_mail_server WHERE name = 'neutralization - disable emails');
SQL
}

neutralize() {
    # one transaction: all of it or nothing (set -e does not stop a function called in a condition)
    { echo 'BEGIN;'; crons_and_mail; cat <<'SQL'; } | psql -X -q -v ON_ERROR_STOP=1 -d "$1" || return 1
-- the credentials OpenERP 6.1 keeps of other services, where their module is installed (its addons,
-- read 01/12/2026: no payment acquirer nor EDI in 6.1): the incoming mail servers (fetchmail), the
-- Google account of the users (google_base_account), the servers base_synchro writes to, the PayPal
-- account of the companies (16 empties paypal_email_account)
DO $$BEGIN
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'fetchmail_server' AND column_name = 'active')
THEN UPDATE fetchmail_server SET active = false; END IF;
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'fetchmail_server' AND column_name = 'password')
THEN UPDATE fetchmail_server SET password = NULL; END IF;
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'res_users' AND column_name = 'gmail_password')
THEN UPDATE res_users SET gmail_password = NULL; END IF;
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'base_synchro_server' AND column_name = 'password')
THEN UPDATE base_synchro_server SET password = 'neutralized'; END IF;
IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'res_company' AND column_name = 'paypal_account')
THEN UPDATE res_company SET paypal_account = NULL; END IF;
END$$;
INSERT INTO ir_config_parameter (key, value) SELECT 'database.is_neutralized', 'true'
WHERE NOT EXISTS (SELECT 1 FROM ir_config_parameter WHERE key = 'database.is_neutralized');
COMMIT;
SQL
    echo "db61: $1 neutralized (crons off, mail servers sent to invalid:1025, the other services' credentials emptied)" >&2
}

load() {
    # load <database> <neutralize: yes or no>, the zip in $work/backup.zip
    python - "$work" <<'PY'
import os, sys, zipfile
work = sys.argv[1]
path = os.path.join(work, "backup.zip")
if not zipfile.is_zipfile(path):
    sys.exit("db61: not a zip: nothing loaded, the database left as it was")
with zipfile.ZipFile(path) as zf:
    if "dump.sql" not in zf.namelist():
        sys.exit("db61: the zip has no dump.sql: nothing loaded, the database left as it was")
    zf.extract("dump.sql", work)
PY
    psql -X -q -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$1' AND pid <> pg_backend_pid()" >/dev/null
    dropdb --if-exists "$1"
    createdb -T template0 -E UTF8 "$1"
    # an old server's dump may say default_with_oids, which PostgreSQL 12 and later refuse
    sed -i '/^SET default_with_oids = /d' "$work/dump.sql"
    psql -X -q -v ON_ERROR_STOP=1 -d "$1" -f "$work/dump.sql" >/dev/null
    psql -X -q -d "$1" -c "UPDATE ir_config_parameter SET value = gen_random_uuid()::text WHERE key = 'database.uuid'" >/dev/null
    echo "db61: $1 loaded" >&2
    if [ "$2" = yes ] && ! neutralize "$1"; then
        dropdb --if-exists "$1"
        echo "db61: not neutralized: the database $1 dropped" >&2
        exit 1
    fi
}

case "$action" in
init)
    modules="${3:-base}"
    case "$modules" in *[!a-z0-9_,]*|"") echo "db61: '$modules' is not a list of modules" >&2; exit 2;; esac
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
    case "${3:-}" in ""|--neutralize) ;; *) echo "usage: db61 load <database> [--neutralize]" >&2; exit 2;; esac
    cat > "$work/backup.zip"
    load "$db" "$([ "${3:-}" = --neutralize ] && echo yes || echo no)"
    ;;
neutralize)
    neutralize "$db"
    ;;
start)
    # closed when it cannot tell: the database server answering (its container may be starting: a few tries),
    # then whether the database is neutralized; only a database psql says is not there (init makes it), or not
    # initialized yet, or not neutralized, starts. An answer is psql's output alone, exactly one of those it may
    # give (a WARNING of the server goes to $errors, never into it); any other is refused.
    errors="$work/start.err"
    tries=0
    until exists="$(psql -X -At -d postgres -c "SELECT 1 FROM pg_database WHERE datname = '$db'" 2>"$errors")"; do
        tries=$((tries + 1))
        if [ "$tries" -ge "${DB61_START_TRIES:-30}" ]; then
            echo "db61: the database server did not answer ($(tail -n 1 "$errors")): OpenERP not started, $db may be neutralized" >&2
            exit 1
        fi
        sleep "${DB61_START_WAIT:-2}"
    done
    case "$exists" in
    "") exit 0;;
    1) ;;
    *) echo "db61: the database server answered '$exists' for $db: OpenERP not started" >&2; exit 1;;
    esac
    # one query, three answers, in no language of the server's: none (not initialized yet), yes (the key there,
    # whatever its value, as cron_guard.py), no
    if ! state="$(psql -X -At -d "$db" -c "SELECT CASE WHEN to_regclass('ir_config_parameter') IS NULL THEN 'none' WHEN EXISTS (SELECT 1 FROM ir_config_parameter WHERE key = 'database.is_neutralized') THEN 'yes' ELSE 'no' END" 2>"$errors")"; then
        echo "db61: $db did not say whether it is neutralized ($(tail -n 1 "$errors")): OpenERP not started" >&2
        exit 1
    fi
    case "$state" in
    none|no) exit 0;;
    yes) ;;
    *) echo "db61: $db answered '$state' to whether it is neutralized: OpenERP not started" >&2; exit 1;;
    esac
    { echo 'BEGIN;'; crons_and_mail; echo 'COMMIT;'; } | psql -X -q -v ON_ERROR_STOP=1 -d "$db"
    echo "db61: $db is neutralized: its crons and mail servers neutralized again before OpenERP starts" >&2
    ;;
verify)
    cat > "$work/backup.zip"
    trap 'dropdb --if-exists "$db" >&2 2>&1; rm -rf "$work"' EXIT
    load "$db" yes
    printf 'OMNIACLI-VERIFY %s\n' "$(psql -X -At -d "$db" -c "SELECT json_build_object(
        'modules', (SELECT count(*) FROM ir_module_module WHERE state = 'installed'),
        'users', (SELECT count(*) FROM res_users WHERE active),
        'companies', (SELECT count(*) FROM res_company),
        'last', (SELECT to_char(max(write_date), 'YYYY-MM-DD HH24:MI') FROM res_partner))")"
    ;;
*)
    echo "usage: db61 init|dump|load|neutralize|verify|start ..." >&2; exit 2
    ;;
esac
