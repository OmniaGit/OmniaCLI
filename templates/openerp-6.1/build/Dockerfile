# OpenERP 6.1 (the last nightly of the branch, 2014-08-04) on Python 2.7: there is no
# official image. Built on the machine at the first creation by the root helper
# (workspace-helper image), from this folder (this file and db61.sh), the package's only; no
# build argument is given (the ARGs below are its own), the tag is of this folder's bytes,
# its RUN on a network of the workspaces' pool, under their firewall.
#
# - Debian 9 stretch, from archive.debian.org: the last Debian with every package OpenERP 6.1
#   imports (python-zsi, python-webdav, python-gdata, python-pychart, python-werkzeug 0.11);
#   Debian 10 dropped some, and it has no security support since 2022 either: the image runs
#   read only, as uid 101, without capabilities (the template's compose.yaml);
# - OpenERP from nightly.odoo.com, checked against its SHA-256 (measured 01/12/2026): the
#   build stops on any other file;
# - psycopg2 2.6.2 of Debian (pinned: the archive of PostgreSQL has 2.8 and later, without the
#   psycopg1 module OpenERP 6.1 imports);
# - PostgreSQL's client of the template's server (PG_MAJOR, from apt-archive.postgresql.org,
#   the archive of stretch's packages): its pg_dump dumps that server, never a newer one.
# the base by its digest (the manifest list of debian:stretch-slim, read 02/12/2026): the tag names the same
# bytes on every machine
FROM debian:stretch-slim@sha256:abaa313c7e1dfe16069a1a42fa254014780f165d4fd084844602edbe29915e70

ARG OPENERP_URL=https://nightly.odoo.com/old/openerp-6.1/6.1.20140804/openerp-6.1-20140804-233536.tar.gz
ARG OPENERP_SHA256=d7ca0b701f50827a260c2156f25d029b319c3392f35a578e07573941a8f3de29
# the newest client of stretch's archive: 14.5 (15 only as a beta), and its libpq (stretch's own 9.6
# cannot authenticate with SCRAM, the default of PostgreSQL 14 and later)
ARG PG_MAJOR=14
# the fingerprint of the PostgreSQL Debian Repository's key (www.postgresql.org/download/linux/debian)
ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
ARG PG_CLIENT=14.5-1.pgdg90+1

RUN set -eux; \
    echo "deb http://archive.debian.org/debian stretch main" > /etc/apt/sources.list; \
    apt-get -o Acquire::Check-Valid-Until=false update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends apt-transport-https ca-certificates curl gnupg; \
    echo "deb https://apt-archive.postgresql.org/pub/repos/apt stretch-pgdg-archive main" \
        > /etc/apt/sources.list.d/pgdg.list; \
    curl -fsSL -o /tmp/pgdg.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc; \
    # the key of PostgreSQL's archive taken by its fingerprint only, read in a keyring of its own (stretch's gpg
    # 2.1 has neither --show-keys nor --import-options show-only)
    export GNUPGHOME="$(mktemp -d)"; \
    gpg --batch --quiet --import /tmp/pgdg.asc; \
    found="$(gpg --batch --with-colons --fingerprint | awk -F: '$1 == "fpr" {print $10; exit}')"; \
    test "$found" = "$PGDG_FINGERPRINT"; \
    rm -rf "$GNUPGHOME"; unset GNUPGHOME; \
    gpg --dearmor < /tmp/pgdg.asc > /etc/apt/trusted.gpg.d/pgdg.gpg; \
    rm -f /tmp/pgdg.asc; \
    apt-get -o Acquire::Check-Valid-Until=false update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        "libpq5=$PG_CLIENT" "postgresql-client-$PG_MAJOR=$PG_CLIENT" \
        python python-babel python-dateutil python-docutils python-feedparser \
        python-gdata python-jinja2 python-ldap python-lxml python-mako python-mock python-openid python-psutil \
        python-psycopg2=2.6.2-1 python-pychart python-pydot python-pyparsing python-reportlab python-simplejson python-tz \
        python-unittest2 python-vatnumber python-vobject python-webdav python-werkzeug python-xlwt python-yaml \
        python-zsi python-pil; \
    curl -fsSL -o /tmp/openerp.tar.gz "$OPENERP_URL"; \
    echo "$OPENERP_SHA256  /tmp/openerp.tar.gz" | sha256sum -c -; \
    mkdir -p /opt/openerp; \
    tar -xzf /tmp/openerp.tar.gz -C /opt/openerp --strip-components=1; \
    rm -f /tmp/openerp.tar.gz; \
    # the one change to OpenERP: its many2many tables were made WITH OIDS, which PostgreSQL 12 and
    # later refuse; nothing of OpenERP reads their oid (grep, 01/12/2026), Odoo 7.0 dropped it too
    test "$(grep -c ') WITH OIDS' /opt/openerp/openerp/osv/orm.py)" = 1; \
    sed -i 's/) WITH OIDS/) WITHOUT OIDS/' /opt/openerp/openerp/osv/orm.py; \
    apt-get purge -y apt-transport-https curl gnupg; apt-get autoremove -y; rm -rf /var/lib/apt/lists/*; \
    groupadd -g 101 odoo; useradd -u 101 -g 101 -d /var/lib/odoo -s /bin/sh odoo; \
    mkdir -p /var/lib/odoo /etc/odoo /mnt/extra-addons /mnt/customer-addons; \
    chown odoo:odoo /var/lib/odoo; \
    printf '%s\n' '#!/bin/sh' \
        '# the connection as the official images of Odoo take it (HOST, PORT, USER, PASSWORD), also as PG*' \
        ': "${HOST:=db}" "${PORT:=5432}" "${USER:=odoo}" "${PASSWORD:=odoo}"' \
        'export PGHOST="${PGHOST:-$HOST}" PGPORT="${PGPORT:-$PORT}" PGUSER="${PGUSER:-$USER}" PGPASSWORD="${PGPASSWORD:-$PASSWORD}"' \
        'case "${1:-}" in' \
        '  ""|openerp-server|odoo) [ $# -gt 0 ] && shift; /usr/local/bin/db61 start || exit 1; exec /opt/openerp/openerp-server -c /etc/odoo/odoo.conf --db_host "$PGHOST" --db_port "$PGPORT" --db_user "$PGUSER" --db_password "$PGPASSWORD" "$@";;' \
        '  *) exec "$@";;' \
        'esac' > /entrypoint.sh; \
    chmod 755 /entrypoint.sh; \
    printf '%s\n' '#!/bin/sh' 'exec /opt/openerp/openerp-server "$@"' > /usr/local/bin/odoo; \
    chmod 755 /usr/local/bin/odoo

# what the panel runs in the container in place of odoo db, odoo neutralize and odoo -i
COPY db61.sh /usr/local/bin/db61
RUN chmod 755 /usr/local/bin/db61

ENV HOME=/var/lib/odoo LANG=C.UTF-8
USER odoo
EXPOSE 8069
ENTRYPOINT ["/entrypoint.sh"]
CMD ["openerp-server"]
