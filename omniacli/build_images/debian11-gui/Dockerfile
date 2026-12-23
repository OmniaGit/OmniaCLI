# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The Linux build machine of the recipes that freeze a Qt program
# (containertype.py): the debian11 image (build_images/debian11), with the
# X11 and Qt libraries a freeze must find to put them in its bundle, a
# virtual display (xvfb) for the tests and the self-test of what was
# frozen, and tesseract for the tests that read the screen.
FROM debian:11
# Debian 11's security updates moved to the archive
RUN sed -i 's#http://deb.debian.org/debian-security#http://archive.debian.org/debian-security#' /etc/apt/sources.list \
 && apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential patchelf ccache rsync dpkg-dev fakeroot libpq-dev ca-certificates curl git file binutils \
    xvfb xauth tesseract-ocr fonts-dejavu-core \
    libxcb1 libxcb-cursor0 libxcb-shape0 libxcb-randr0 libxcb-icccm4 \
    libxcb-keysyms1 libxcb-xinerama0 libxcb-image0 libxcb-render-util0 \
    libxcb-sync1 libxcb-xfixes0 libxcb-shm0 libxcb-xkb1 libx11-xcb1 \
    libxkbcommon-x11-0 libegl1 libgl1 libglib2.0-0 libfontconfig1 libdbus-1-3 \
    libatk1.0-0 libatk-bridge2.0-0 libgtk-3-0 libgdk-pixbuf2.0-0 \
    libcairo2 libpango-1.0-0 \
 && rm -rf /var/lib/apt/lists/*
# the python-build-standalone build the omniacli package bundles (postinst), checked by its sha256
ARG PYTHON_URL=https://github.com/astral-sh/python-build-standalone/releases/download/20261020/cpython-3.12.15%2B20261020-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz
ARG PYTHON_SHA256=7d6ef1164fb94c4b60d913340610fc7e0ef8e3d1b705aa5628b299b08cbdd4b5
RUN curl -fsSL -o /tmp/python.tar.gz "$PYTHON_URL" \
 && echo "$PYTHON_SHA256  /tmp/python.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/python.tar.gz -C /opt && rm /tmp/python.tar.gz && /opt/python/bin/python3 --version
# the standalone Python names clang as its compiler: the image has gcc
ENV CC=gcc CXX=g++ LDSHARED="gcc -shared"
