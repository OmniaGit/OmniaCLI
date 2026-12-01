# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What odoo db dump, odoo db load and odoo neutralize do (Odoo 16 and
later), for an Odoo 12 to 15, whose command line has neither: run by the
compose helper in a container of the instance's image, with its python3 (3.5
in odoo:12.0: no f-string here), the text in OMNIACLI_LEGACY:

    python3 -c "$OMNIACLI_LEGACY" dump <database> <zip>
    python3 -c "$OMNIACLI_LEGACY" load <database> <zip> [--neutralize]
    python3 -c "$OMNIACLI_LEGACY" neutralize <database>
    python3 -c "$OMNIACLI_LEGACY" drop <database>

The zip is the one of Odoo's database manager (odoo.service.db.dump_db:
dump.sql, filestore/, manifest.json), the same as odoo db dump's of Odoo 16
and later. load drops the database and its filestore first, as odoo db load
--force, then restores it as a copy (a new database.uuid), as odoo db load.

Odoo's configuration is the image's (ODOO_RC, /etc/odoo/odoo.conf), the
connection the PG* variables the helper exports, as for odoo db. What it says
goes to the error output; the database's name is checked here too.

neutralize runs STATEMENTS, Odoo 16's data/neutralize.sql of the modules an
Odoo 12 to 15 also has, written for their tables (payment_acquirer before
payment_provider), each in a savepoint: a table or column the database does
not have (a module not installed) is skipped and said; then the mail server
neutralize adds, host "invalid" port 1025, with the columns its Odoo has."""

import os
import re
import shutil
import subprocess
import sys
import zipfile
from contextlib import ExitStack, closing

import odoo
from odoo.service import db as service_db

DATABASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\Z")
# a table or a column the database does not have: the module is not installed
MISSING = ("42P01", "42703")
STATEMENTS = [
    ("mail servers off", "UPDATE ir_mail_server SET active = false"),
    ("crons off, but the autovacuum",
     "UPDATE ir_cron SET active = false WHERE id NOT IN (SELECT res_id FROM ir_model_data "
     "WHERE model = 'ir.cron' AND name = 'autovacuum_job' AND module = 'base')"),
    ("the neutralization flag",
     "INSERT INTO ir_config_parameter (key, value) VALUES ('database.is_neutralized', true) "
     "ON CONFLICT (key) DO UPDATE SET value = true"),
    ("the templates' own mail servers", "UPDATE mail_template SET mail_server_id = NULL"),
    ("incoming mail servers off", "UPDATE fetchmail_server SET active = false"),
    ("payment acquirers off (13 to 15)",
     "UPDATE payment_acquirer SET state = 'disabled' WHERE state NOT IN ('test', 'disabled')"),
    ("payment acquirers in test (12)", "UPDATE payment_acquirer SET environment = 'test'"),
    ("payment providers off",
     "UPDATE payment_provider SET state = 'disabled' WHERE state NOT IN ('test', 'disabled')"),
    ("delivery carriers in test", "UPDATE delivery_carrier SET prod_environment = false"),
    ("external delivery carriers off",
     "UPDATE delivery_carrier SET active = false WHERE delivery_type NOT IN ('fixed', 'base_on_rule')"),
    ("OAuth providers off", "UPDATE auth_oauth_provider SET enabled = false"),
    ("IAP accounts off", "UPDATE iap_account SET account_token = REGEXP_REPLACE(account_token, '(\\+.*)?$', '+disabled')"),
    ("Google Calendar tokens (users)",
     "UPDATE res_users SET google_calendar_rtoken = NULL, google_calendar_token = NULL"),
    ("Google Calendar tokens", "UPDATE google_calendar_credentials SET calendar_rtoken = NULL, calendar_token = NULL"),
    ("Microsoft Calendar tokens", "UPDATE res_users SET microsoft_calendar_token = NULL, microsoft_calendar_rtoken = NULL"),
    ("reCAPTCHA keys",
     "UPDATE ir_config_parameter SET value = '' WHERE key IN ('recaptcha_public_key', 'recaptcha_private_key')"),
    ("websites without their domain", "UPDATE website SET domain = NULL"),
    ("websites without CDN", "UPDATE website SET cdn_activated = false"),
    ("websites closed to robots", "UPDATE website SET robots_txt = E'User-agent: *\\nDisallow: /'"),
    ("Adyen of the point of sale in test", "UPDATE pos_payment_method SET adyen_test_mode = true"),
]
# base/data/neutralize.sql's server: Odoo sends through it, never through a server of odoo.conf
DUMMY_SERVER = {"name": "neutralization - disable emails", "smtp_host": "invalid", "smtp_port": 1025,
                "smtp_encryption": "none", "active": True, "smtp_authentication": "login"}


def say(text):
    sys.stderr.write("legacy_db: %s\n" % text)
    sys.stderr.flush()


def database(name):
    if not DATABASE.match(name or ""):
        raise SystemExit("legacy_db: %r is not a database name" % name)
    return name


def exec_pg_command(name, *args):
    """Odoo's exec_pg_command, its output to a null device open for writing
    and its errors to ours: Odoo 12 to 14 give pg_dump a null device open for
    reading, which pg_dump 16.0 of odoo:14.0 refuses («could not open stdout
    for appending»: the database manager's backup of that image fails), and
    every one of them hides what pg_dump or psql said."""
    prog = odoo.tools.misc.find_pg_tool(name)
    with open(os.devnull, "w") as null:
        code = subprocess.call((prog,) + args, env=odoo.tools.misc.exec_pg_environ(), stdout=null,
                               stderr=sys.stderr.fileno())
    if code:
        raise Exception("Postgres subprocess %s error %s" % ((prog,) + args, code))


def configure():
    """The image's configuration (ODOO_RC), its logging to the error output;
    the database manager's functions allowed in this process only (list_db
    is False in the instance's odoo.conf: its web manager stays closed)."""
    odoo.tools.config.parse_config([])
    odoo.tools.config["list_db"] = True
    odoo.netsvc.init_logger()
    odoo.tools.exec_pg_command = odoo.tools.misc.exec_pg_command = exec_pg_command


def exists(name):
    with closing(odoo.sql_db.db_connect("postgres").cursor()) as cr:
        cr.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        return bool(cr.fetchone())


def drop(name):
    """The database and its filestore gone (nothing when there is none)."""
    odoo.modules.registry.Registry.delete(name)
    odoo.sql_db.close_db(name)
    with closing(odoo.sql_db.db_connect("postgres").cursor()) as cr:
        cr._cnx.autocommit = True
        cr.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        if cr.fetchone():
            cr.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                       "WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            # the name checked by database(): letters, digits, _ . -
            cr.execute('DROP DATABASE "%s"' % name)
            say("database %s dropped" % name)
    folder = odoo.tools.config.filestore(name)
    if os.path.isdir(folder):
        shutil.rmtree(folder)
        say("filestore of %s removed" % name)


def columns(cr, table):
    cr.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s "
               "AND table_schema = current_schema()", (table,))
    return {row[0] for row in cr.fetchall()}


def neutralize(name):
    with closing(odoo.sql_db.db_connect(name).cursor()) as cr:
        # psycopg2's own cursor on Odoo's connection: Odoo's would log every skipped statement as an ERROR
        raw = cr._cnx.cursor()
        for label, sql in STATEMENTS:
            raw.execute("SAVEPOINT omniacli_neutralize")
            try:
                raw.execute(sql)
            except Exception as exc:  # psycopg2's, of this image's version
                raw.execute("ROLLBACK TO SAVEPOINT omniacli_neutralize")
                if getattr(exc, "pgcode", None) in MISSING:
                    say("not in this database: %s" % label)
                    continue
                raise
            raw.execute("RELEASE SAVEPOINT omniacli_neutralize")
            say("%s: %d rows" % (label, raw.rowcount))
        known = columns(cr, "ir_mail_server")
        values = [(k, v) for k, v in sorted(DUMMY_SERVER.items()) if k in known]
        cr.execute("INSERT INTO ir_mail_server (%s) VALUES (%s)" % (", ".join(k for k, _ in values),
                                                                    ", ".join(["%s"] * len(values))),
                   [v for _, v in values])
        say("the mail server neutralize adds: invalid:1025")
        cr.commit()
    say("database %s neutralized" % name)


def main(argv):
    if len(argv) < 2 or argv[0] not in ("dump", "load", "neutralize", "drop"):
        raise SystemExit("usage: dump <database> <zip> | load <database> <zip> [--neutralize] | "
                         "neutralize <database> | drop <database>")
    action, name = argv[0], database(argv[1])
    configure()
    if action == "dump":
        if len(argv) != 3:
            raise SystemExit("usage: dump <database> <zip>")
        with open(argv[2], "wb") as stream:
            service_db.dump_db(name, stream, "zip")
        say("database %s dumped with its filestore" % name)
    elif action == "load":
        if len(argv) not in (3, 4) or argv[3:] not in ([], ["--neutralize"]):
            raise SystemExit("usage: load <database> <zip> [--neutralize]")
        if not zipfile.is_zipfile(argv[2]):
            # as odoo db load: nothing dropped for a file Odoo's restore would take for pg_restore's
            raise SystemExit("legacy_db: not a zipped dump of Odoo: nothing loaded, the database left as it was")
        drop(name)
        # a copy, as odoo db load: a new database.uuid and database.secret
        service_db.restore_db(name, argv[2], copy=True)
        say("database %s loaded from %s" % (name, os.path.basename(argv[2])))
        if argv[3:]:
            neutralize(name)
    elif action == "neutralize":
        if not exists(name):
            raise SystemExit("legacy_db: no database %s" % name)
        neutralize(name)
    else:
        drop(name)


# Odoo 12 to 14 make an Environment only inside Environment.manage() (restore_db makes one); 15 has it still,
# as a no-op
with getattr(odoo.api.Environment, "manage", ExitStack)():
    main(sys.argv[1:])
