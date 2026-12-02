# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The review of Odoo 12 to 15 (01/12/2026): the neutralization of legacy_db.py as complete as Odoo 16's
data/neutralize.sql (the payment providers' keys, the EDI), a load that leaves no copy half neutralized, the
mail's count without reading the bodies, the zero-downtime update on Python 3.5, the key of PostgreSQL's
archive pinned for OpenERP 6.1, a remote password that starts with a dash.

legacy_db.py imports odoo: it is run here on a fake odoo, which records what the script asks of it."""

import ast
import io
import sys
import types
import zipfile
from pathlib import Path

import pytest

from omniacli import composehelper, workspacehelper, zerodowntime
from omniacli.composehelper import HelperError
from omniacli.jobs import JobFailed

from .test_remote_database import GOOD
from .test_zerodowntime import job, zd  # noqa: F401 - the zd fixture

LEGACY = Path(composehelper.__file__).parent / "odoo" / "legacy_db.py"
STAGED = Path(__file__).parent.parent / "templates" / "openerp-6.1" / "build"


def _literal(name):
    tree = ast.parse(LEGACY.read_text())
    return next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                and getattr(n.targets[0], "id", "") == name)


# the keys Odoo 16's payment_*/data/neutralize.sql empty (odoo 16.0, read 01/12/2026), and those of the same
# providers in Odoo 12 to 15 under their own names (odoo:12.0 to 15.0, payment_*/models, 01/12/2026)
KEYS_16 = {"stripe_secret_key", "stripe_publishable_key", "stripe_webhook_secret", "adyen_merchant_account",
           "adyen_api_key", "adyen_hmac_key", "authorize_login", "authorize_transaction_key",
           "authorize_signature_key", "authorize_client_key", "ogone_pspid", "ogone_userid", "ogone_password",
           "ogone_shakey_in", "ogone_shakey_out", "paypal_email_account", "paypal_seller_account",
           "paypal_pdt_token", "buckaroo_website_key", "buckaroo_secret_key", "sips_merchant_id", "sips_secret",
           "payulatam_merchant_id", "payulatam_account_id", "payulatam_api_key", "payumoney_merchant_key",
           "payumoney_merchant_salt", "alipay_merchant_partner_id", "alipay_md5_signature_key",
           "alipay_seller_email", "mollie_api_key", "aps_merchant_identifier", "aps_access_code", "aps_sha_request",
           "aps_sha_response", "asiapay_merchant_id", "asiapay_currency_id", "asiapay_secure_hash_secret",
           "asiapay_secure_hash_function", "flutterwave_public_key", "flutterwave_secret_key",
           "flutterwave_webhook_secret", "mercado_pago_access_token", "razorpay_key_id", "razorpay_key_secret",
           "razorpay_webhook_secret", "worldline_pspid", "worldline_api_key", "worldline_api_secret",
           "worldline_webhook_key", "worldline_webhook_secret"}
KEYS_12_15 = {"brq_websitekey", "brq_secretkey", "adyen_skin_code", "adyen_skin_hmac_key", "paypal_api_username",
              "paypal_api_password", "paypal_api_access_token"}


def test_every_key_of_a_payment_provider_is_emptied():
    keys = _literal("PAYMENT_KEYS")
    assert set(keys) >= KEYS_16 | KEYS_12_15 and len(set(keys)) == len(keys)
    assert _literal("PAYMENT_TABLES") == ("payment_acquirer", "payment_provider")
    sql = "\n".join(s for _, s in _literal("STATEMENTS"))
    # Odoo 12: no state, an environment and the publication on the website
    assert "UPDATE payment_acquirer SET website_published = false" in sql
    assert "UPDATE payment_acquirer SET environment = 'test'" in sql


def test_the_edi_and_the_rest_of_odoo_16_are_neutralized():
    sql = "\n".join(s for _, s in _literal("STATEMENTS"))
    for wanted in (
            "INSERT INTO ir_config_parameter (key, value) VALUES ('account_edi_proxy_client.demo', true) "
            "ON CONFLICT (key) DO UPDATE SET value = true",
            "UPDATE res_company SET l10n_es_edi_test_env = true",
            "UPDATE res_company SET l10n_in_edi_production_env = false, l10n_in_edi_username = NULL, "
            "l10n_in_edi_password = NULL, l10n_in_edi_token = NULL, l10n_in_edi_token_validity = NULL",
            "UPDATE res_company SET l10n_in_edi_ewaybill_username = NULL, l10n_in_edi_ewaybill_password = NULL, "
            "l10n_in_edi_ewaybill_auth_validity = NULL",
            "UPDATE res_company SET l10n_eg_production_env = false, l10n_eg_client_secret = 'dummy'",
            "UPDATE res_company SET l10n_ke_cu_proxy_address = ''",
            "UPDATE res_company SET l10n_sa_api_mode = 'sandbox'",
            "UPDATE delivery_carrier SET mondialrelay_brand = 'BDTEST  '",
            "DELETE FROM ir_config_parameter WHERE key = 'website_jitsi.jitsi_server_domain'",
            "UPDATE website SET google_places_api_key = 'dummy'",
            "UPDATE res_users SET google_synchronization_stopped = true",
            "UPDATE google_calendar_credentials SET calendar_rtoken = NULL, calendar_token = NULL",
            "UPDATE google_calendar_credentials SET synchronization_stopped = true",
            "UPDATE res_users SET microsoft_synchronization_stopped = true"):
        assert wanted in sql, wanted
    # what Odoo 16 has and 12 to 15 do not, said in the script
    source = LEGACY.read_text()
    for why in ("web.neutralize_banner", "website.neutralize_ribbon", "account_peppol"):
        assert why in source


# --- legacy_db.py run on a fake odoo -------------------------------------------------------------------------

class _Raw:
    """psycopg2's cursor: rowcount is the last command's, -1 after a SAVEPOINT or a RELEASE."""

    def __init__(self, db):
        self.db, self.rowcount = db, -1

    def execute(self, sql, args=None):
        self.db.log.append(sql)
        if sql.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")):
            self.rowcount = -1
            return
        if self.db.fail and self.db.fail in sql:
            exc = Exception("permission denied")
            exc.pgcode = "42501"
            raise exc
        missing = next((t for t in self.db.missing if t in sql), None)
        if missing:
            exc = Exception(f"relation {missing} does not exist")
            exc.pgcode = "42P01"
            raise exc
        self.rowcount = 3


class _Cursor:
    def __init__(self, db):
        self.db, self._cnx = db, types.SimpleNamespace(cursor=lambda: _Raw(db), autocommit=False)
        self.rows = []

    def execute(self, sql, args=None):
        self.db.log.append(sql)
        if "information_schema.columns" in sql:
            table = args[0]
            self.rows = [(c,) for c in self.db.columns.get(table, ())]
        elif sql.startswith("SELECT 1 FROM pg_database"):
            self.rows = [(1,)] if args[0] in self.db.databases else []
        elif sql.startswith("DROP DATABASE"):
            self.db.dropped.append(sql)
        else:
            self.rows = []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def commit(self):
        self.db.log.append("COMMIT")

    def close(self):
        pass


class _Db:
    def __init__(self, tmp_path, **kw):
        self.log, self.dropped, self.restored, self.said = [], [], [], []
        self.databases = {"shop"}
        self.missing = kw.get("missing", ())
        self.fail = kw.get("fail")
        self.columns = kw.get("columns", {"ir_mail_server": ["name", "smtp_host", "smtp_port", "active"],
                                          "payment_acquirer": ["state", "stripe_secret_key", "stripe_publishable_key",
                                                               "stripe_webhook_secret", "name"]})
        self.store = tmp_path / "filestore"


def _odoo(monkeypatch, db):
    odoo = types.ModuleType("odoo")

    class Config(dict):
        def parse_config(self, args):
            pass

        def filestore(self, name):
            return str(db.store / name)
    odoo.tools = types.SimpleNamespace(config=Config(list_db=False), misc=types.SimpleNamespace(
        find_pg_tool=lambda n: n, exec_pg_environ=lambda: {}))
    odoo.netsvc = types.SimpleNamespace(init_logger=lambda: None)
    odoo.sql_db = types.SimpleNamespace(db_connect=lambda name: types.SimpleNamespace(cursor=lambda: _Cursor(db)),
                                        close_db=lambda name: None)
    odoo.modules = types.SimpleNamespace(registry=types.SimpleNamespace(
        Registry=types.SimpleNamespace(delete=lambda name: None)))
    odoo.api = types.SimpleNamespace(Environment=types.SimpleNamespace())
    service = types.ModuleType("odoo.service")
    service_db = types.ModuleType("odoo.service.db")
    service_db.restore_db = lambda name, path, copy=False: db.restored.append((name, copy))
    service_db.dump_db = lambda name, stream, fmt: None
    service.db = service_db
    odoo.service = service
    for name, module in (("odoo", odoo), ("odoo.service", service), ("odoo.service.db", service_db)):
        monkeypatch.setitem(sys.modules, name, module)


def _run(monkeypatch, db, *argv):
    _odoo(monkeypatch, db)
    err = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["-c", *argv])
    monkeypatch.setattr(sys, "stderr", err)
    code = 0
    try:
        exec(compile(LEGACY.read_text(), "legacy_db.py", "exec"), {"__name__": "__main__"})
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    except Exception:  # noqa: BLE001 - what python3 -c would end with: a traceback, exit 1
        code = 1
    return code, err.getvalue()


def _zip(tmp_path, names=("dump.sql", "manifest.json")):
    path = tmp_path / "backup.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name in names:
            zf.writestr(name, "")
    return path


def test_a_count_is_the_statement_s_not_the_release_s(monkeypatch, tmp_path):
    db = _Db(tmp_path, missing=("fetchmail_server",))
    code, said = _run(monkeypatch, db, "neutralize", "shop")
    assert code == 0, said
    assert "crons off, but the autovacuum: 3 rows" in said and "-1 rows" not in said
    assert "not in this database: incoming mail servers off" in said
    # the keys of the providers the database has, each in its own savepoint
    for key in ("stripe_secret_key", "stripe_publishable_key", "stripe_webhook_secret"):
        statement = f"UPDATE payment_acquirer SET {key} = NULL"
        assert statement in db.log
        at = db.log.index(statement)
        assert db.log[at - 1] == "SAVEPOINT omniacli_neutralize" and db.log[at + 1] == "RELEASE SAVEPOINT omniacli_neutralize"
    assert "UPDATE payment_acquirer SET name = NULL" not in db.log


def test_a_load_whose_neutralization_fails_leaves_no_copy(monkeypatch, tmp_path):
    db = _Db(tmp_path, fail="UPDATE ir_mail_server SET active = false")
    code, said = _run(monkeypatch, db, "load", "shop", str(_zip(tmp_path)), "--neutralize")
    assert code != 0 and db.restored == [("shop", True)]
    # dropped before the load, and again after the neutralization failed
    assert len(db.dropped) == 2 and "not neutralized: the database shop dropped" in said


def test_a_zip_without_dump_sql_drops_nothing(monkeypatch, tmp_path):
    db = _Db(tmp_path)
    code, said = _run(monkeypatch, db, "load", "shop", str(_zip(tmp_path, ("manifest.json",))), "--neutralize")
    assert code != 0 and db.dropped == [] and db.restored == []
    assert "has no dump.sql" in said


# --- the mail's count ---------------------------------------------------------------------------------------

def test_the_mail_s_count_does_not_read_the_bodies(tmp_path, monkeypatch):
    """Odoo 16 to 20: failure_type read as a column, as before; 12 to 14 (no such column): the same count without it,
    asked only when PostgreSQL says the column is not there. No row turned into JSON, no body read."""
    sql = composehelper.mail_query(0)
    assert "to_jsonb" not in sql and "failure_type IN ('mail_email_invalid'" in sql
    legacy = composehelper.mail_query(0, legacy=True)
    assert "to_jsonb" not in legacy and "failure_type" not in legacy and "failure_reason ~*" in legacy
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    monkeypatch.setattr(composehelper, "psql_options", lambda project, name: ())
    [cmd] = composehelper.commands(tmp_path, "pg-mail", ["db", "shop", "0"])
    assert cmd[-2:] == [composehelper.mail_query(0), composehelper.mail_query(0, legacy=True)]
    script = composehelper.SCRIPTS["pg-mail"]
    assert '-c "$2"' in script and '-c "$3"' in script and "*failure_type*" in script
    # the profiles keep their own, of one query
    assert "$3" not in composehelper.SCRIPTS["pg-profiles"]


# --- the zero-downtime update on Python 3.5 -----------------------------------------------------------------

def test_next_update_ends_with_its_own_code_on_python_35():
    assert composehelper.OLD_PYTHON_EXIT not in (0, 1, 2)
    nxt, upd = composehelper.SCRIPTS["next-update"], composehelper.SCRIPTS["update"]
    assert f"exit {composehelper.OLD_PYTHON_EXIT}; }}" in nxt and "exit 0; }" not in nxt
    assert "exit 0; }" in upd


async def test_the_zero_downtime_update_of_odoo_12_says_to_update_by_name(zd):  # noqa: F811
    zd["push"]("19.0.1.0.1", "    a = fields.Char()\n\n    def hello(self):\n        return 2\n")
    zd["state"]["answers"]["next-update"] = (composehelper.OLD_PYTHON_EXIT, composehelper.OLD_PYTHON)
    j = job()
    with pytest.raises(JobFailed, match="update them by name"):
        await zerodowntime.ops.pull_restart(j, zd["instance"])
    found = [h[0] for h in zd["state"]["helpers"]]
    assert "next-start" not in found and not any(a.startswith("upstream") for a in found)


# --- OpenERP 6.1, a remote password -------------------------------------------------------------------------

def test_the_key_of_postgresql_s_archive_is_pinned():
    docker = (STAGED / "Dockerfile").read_text()
    assert "B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8" in docker
    assert "--with-colons --fingerprint" in docker and 'test "$found" = "$PGDG_FINGERPRINT"' in docker


def test_a_remote_password_that_starts_with_a_dash_is_refused():
    with pytest.raises(HelperError, match="may not start with -") as refused:
        workspacehelper.remote_spec({**GOOD, "password": "-Sup3r_secret"})
    assert "Sup3r_secret" not in str(refused.value)
