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
    # payment: the state (13 to 15, and 16's payment_provider), the environment and the publication (12, which
    # has no state); every provider's keys are emptied by PAYMENT_KEYS below
    ("payment acquirers off (13 to 15)",
     "UPDATE payment_acquirer SET state = 'disabled' WHERE state NOT IN ('test', 'disabled')"),
    ("payment acquirers in test (12)", "UPDATE payment_acquirer SET environment = 'test'"),
    ("payment acquirers off the website (12)", "UPDATE payment_acquirer SET website_published = false"),
    ("payment providers off",
     "UPDATE payment_provider SET state = 'disabled' WHERE state NOT IN ('test', 'disabled')"),
    ("delivery carriers in test", "UPDATE delivery_carrier SET prod_environment = false"),
    ("external delivery carriers off",
     "UPDATE delivery_carrier SET active = false WHERE delivery_type NOT IN ('fixed', 'base_on_rule')"),
    ("Mondial Relay in test", "UPDATE delivery_carrier SET mondialrelay_brand = 'BDTEST  '"),
    ("OAuth providers off", "UPDATE auth_oauth_provider SET enabled = false"),
    ("IAP accounts off", "UPDATE iap_account SET account_token = REGEXP_REPLACE(account_token, '(\\+.*)?$', '+disabled')"),
    # the EDI: the proxy of account_edi_proxy_client (14 and 15, l10n_it_edi_sdicoop's too) in demo, the
    # companies' own connections
    ("EDI proxy in demo",
     "INSERT INTO ir_config_parameter (key, value) VALUES ('account_edi_proxy_client.demo', true) "
     "ON CONFLICT (key) DO UPDATE SET value = true"),
    ("Spanish SII in test", "UPDATE res_company SET l10n_es_edi_test_env = true"),
    ("Indian EDI off",
     "UPDATE res_company SET l10n_in_edi_production_env = false, l10n_in_edi_username = NULL, "
     "l10n_in_edi_password = NULL, l10n_in_edi_token = NULL, l10n_in_edi_token_validity = NULL"),
    ("Indian e-way bill off",
     "UPDATE res_company SET l10n_in_edi_ewaybill_username = NULL, l10n_in_edi_ewaybill_password = NULL, "
     "l10n_in_edi_ewaybill_auth_validity = NULL"),
    ("Egyptian ETA off", "UPDATE res_company SET l10n_eg_production_env = false, l10n_eg_client_secret = 'dummy'"),
    ("Kenyan control unit off", "UPDATE res_company SET l10n_ke_cu_proxy_address = ''"),
    ("Saudi EDI in sandbox", "UPDATE res_company SET l10n_sa_api_mode = 'sandbox'"),
    # the calendars: their tokens, and their synchronization stopped where the column is (a statement each, so
    # that one missing column does not keep the tokens)
    ("Google Calendar tokens (users)",
     "UPDATE res_users SET google_calendar_rtoken = NULL, google_calendar_token = NULL"),
    ("Google Calendar stopped (users)", "UPDATE res_users SET google_synchronization_stopped = true"),
    ("Google Calendar tokens", "UPDATE google_calendar_credentials SET calendar_rtoken = NULL, calendar_token = NULL"),
    ("Google Calendar stopped", "UPDATE google_calendar_credentials SET synchronization_stopped = true"),
    ("Microsoft Calendar tokens", "UPDATE res_users SET microsoft_calendar_token = NULL, microsoft_calendar_rtoken = NULL"),
    ("Microsoft Calendar stopped", "UPDATE res_users SET microsoft_synchronization_stopped = true"),
    ("reCAPTCHA keys",
     "UPDATE ir_config_parameter SET value = '' WHERE key IN ('recaptcha_public_key', 'recaptcha_private_key')"),
    ("Jitsi server of the events", "DELETE FROM ir_config_parameter WHERE key = 'website_jitsi.jitsi_server_domain'"),
    ("websites without their domain", "UPDATE website SET domain = NULL"),
    ("websites without CDN", "UPDATE website SET cdn_activated = false"),
    ("websites closed to robots", "UPDATE website SET robots_txt = E'User-agent: *\\nDisallow: /'"),
    ("websites without Google Places", "UPDATE website SET google_places_api_key = 'dummy'"),
    ("Adyen of the point of sale in test", "UPDATE pos_payment_method SET adyen_test_mode = true"),
]
# Odoo 16's neutralize.sql left out, and why: web.neutralize_banner and website.neutralize_ribbon are views of
# 16 (12 to 15 have none to switch on); account_peppol is a module of 16 and later (it would set the EDI proxy's
# demo to 'test', none of 12 to 15 has it)
#
# every key of a payment provider Odoo 16's payment_*/data/neutralize.sql empties, and the same keys of 12 to 15
# under their own names (odoo:12.0 to 15.0, payment_*/models, 01/12/2026: brq_* of Buckaroo before 15, the skin
# of Adyen before 15, the API of PayPal in 12): emptied in PAYMENT_TABLES where the column is, a statement each
PAYMENT_TABLES = ("payment_acquirer", "payment_provider")
PAYMENT_KEYS = (
    "stripe_secret_key", "stripe_publishable_key", "stripe_webhook_secret",
    "adyen_merchant_account", "adyen_api_key", "adyen_hmac_key", "adyen_skin_code", "adyen_skin_hmac_key",
    "authorize_login", "authorize_transaction_key", "authorize_signature_key", "authorize_client_key",
    "ogone_pspid", "ogone_userid", "ogone_password", "ogone_shakey_in", "ogone_shakey_out",
    "paypal_email_account", "paypal_seller_account", "paypal_pdt_token", "paypal_api_username",
    "paypal_api_password", "paypal_api_access_token",
    "buckaroo_website_key", "buckaroo_secret_key", "brq_websitekey", "brq_secretkey",
    "sips_merchant_id", "sips_secret",
    "payulatam_merchant_id", "payulatam_account_id", "payulatam_api_key",
    "payumoney_merchant_key", "payumoney_merchant_salt",
    "alipay_merchant_partner_id", "alipay_md5_signature_key", "alipay_seller_email",
    "mollie_api_key",
    "aps_merchant_identifier", "aps_access_code", "aps_sha_request", "aps_sha_response",
    "asiapay_merchant_id", "asiapay_currency_id", "asiapay_secure_hash_secret", "asiapay_secure_hash_function",
    "flutterwave_public_key", "flutterwave_secret_key", "flutterwave_webhook_secret",
    "mercado_pago_access_token",
    "razorpay_key_id", "razorpay_key_secret", "razorpay_webhook_secret",
    "worldline_pspid", "worldline_api_key", "worldline_api_secret", "worldline_webhook_key",
    "worldline_webhook_secret",
)
# base/data/neutralize.sql's server: Odoo sends through it, never through a server of odoo.conf
DUMMY_SERVER = {"name": "neutralization - disable emails", "smtp_host": "invalid", "smtp_port": 1025,
                "smtp_encryption": "none", "active": True, "smtp_authentication": "login"}


def say(text):
    sys.stderr.write("legacy_db: %s\n" % text)
    sys.stderr.flush()


def fail(text):
    """Said in the job, then the exit code 1."""
    say(text)
    raise SystemExit(1)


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


def statement(raw, label, sql):
    """One statement in its own savepoint; a table or column the database
    does not have skipped and said, any other error raised. Its count read
    before the savepoint is released (a RELEASE has none of its own)."""
    raw.execute("SAVEPOINT omniacli_neutralize")
    try:
        raw.execute(sql)
    except Exception as exc:  # psycopg2's, of this image's version
        raw.execute("ROLLBACK TO SAVEPOINT omniacli_neutralize")
        if getattr(exc, "pgcode", None) in MISSING:
            say("not in this database: %s" % label)
            return
        raise
    count = raw.rowcount
    raw.execute("RELEASE SAVEPOINT omniacli_neutralize")
    say("%s: %d rows" % (label, count))


def neutralize(name):
    with closing(odoo.sql_db.db_connect(name).cursor()) as cr:
        # psycopg2's own cursor on Odoo's connection: Odoo's would log every skipped statement as an ERROR
        raw = cr._cnx.cursor()
        for label, sql in STATEMENTS:
            statement(raw, label, sql)
        for table in PAYMENT_TABLES:
            known = columns(cr, table)
            for key in PAYMENT_KEYS:
                if key in known:
                    # the names are this script's own (PAYMENT_TABLES, PAYMENT_KEYS), never the database's
                    statement(raw, "%s.%s emptied" % (table, key), "UPDATE %s SET %s = NULL" % (table, key))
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
        with zipfile.ZipFile(argv[2]) as zf:
            if "dump.sql" not in zf.namelist():
                fail("the zip has no dump.sql: nothing loaded, the database left as it was")
        drop(name)
        # a copy, as odoo db load: a new database.uuid and database.secret
        service_db.restore_db(name, argv[2], copy=True)
        say("database %s loaded from %s" % (name, os.path.basename(argv[2])))
        if argv[3:]:
            try:
                neutralize(name)
            except BaseException as exc:
                # a copy that is not neutralized would send the production's mail and run its crons: never kept
                say("the neutralization failed (%s: %s)" % (type(exc).__name__, exc))
                drop(name)
                fail("not neutralized: the database %s dropped" % name)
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
