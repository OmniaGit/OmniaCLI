# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run by the venv's python of an Odoo instance (as the user it runs as),
with the folder of odoo-bin on PYTHONPATH: the instance's database dropped
with its filestore by Odoo's own function, the one of the database
manager's Delete: odoo.service.db.exp_drop (Odoo 18, 19),
odoo.modules.db.drop (Odoo 20). Both end the database's other connections
first.

    drop_database.py <odoo config> <database>

A database that is not there is no error. One still there after the drop
is: Odoo 18 and 19 drop only a database their list_dbs lists, and say
nothing of one they leave.
"""

import sys


def main(argv):
    config, database = argv[1], argv[2]
    # Odoo 19 and later import their parts only when asked
    import odoo
    import odoo.modules.registry  # noqa: F401
    import odoo.sql_db  # noqa: F401
    import odoo.tools

    odoo.tools.config.parse_config(["-c", config])
    try:
        # Odoo 20
        from odoo.modules.db import drop, exist
    except ImportError:
        from odoo.service.db import exp_db_exist as exist
        from odoo.service.db import exp_drop as drop
    if not exist(database):
        print("database %s is not there: nothing to drop" % database)
        return
    drop(database)
    if exist(database):
        raise SystemExit("database %s is still there after Odoo's drop: its PostgreSQL user may not own it"
                         % database)
    print("database %s dropped, with its filestore" % database)


if __name__ == "__main__":
    main(sys.argv)
