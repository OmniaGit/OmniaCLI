# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The Linux build machine of the recipes (containertype.py): Debian 11, so
# that what is built runs on Debian 11 and later (glibc 2.31), with C
# compilers, the Debian packaging tools and Python 3.12 in /opt/python.
# A machine of type Linux container names this folder in "Built from".
FROM debian:11
# Debian 11's security updates moved to the archive
RUN sed -i 's#http://deb.debian.org/debian-security#http://archive.debian.org/debian-security#' /etc/apt/sources.list \
 && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential patchelf ccache rsync dpkg-dev fakeroot libpq-dev ca-certificates curl git file binutils \
 && rm -rf /var/lib/apt/lists/*
# the python-build-standalone build the omniacli package bundles (postinst), checked by its sha256
ARG PYTHON_URL=https://github.com/astral-sh/python-build-standalone/releases/download/20261020/cpython-3.12.15%2B20261020-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
ARG PYTHON_SHA256=7d6ef1164fb94c4b60d913340610fc7e0ef8e3d1b705aa5628b299b08cbdd4b5
RUN curl -fsSL -o /tmp/python.tar.gz "$PYTHON_URL" \
 && echo "$PYTHON_SHA256  /tmp/python.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/python.tar.gz -C /opt && rm /tmp/python.tar.gz && /opt/python/bin/python3 --version
# the standalone Python names clang as its compiler: the image has gcc
ENV CC=gcc CXX=g++ LDSHARED="gcc -shared"
