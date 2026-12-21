# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The objects of OmniaCLI: the things it works on (a git repository, a
machine, a space...), each a type that says its data and its actions, and
is an add-in: the ones that come with OmniaCLI are loaded the same way as
those of an installed package.

- api.py: the contract, all that a type imports;
- registry.py: the types found (the only list of the built-in ones);
- store.py: the objects defined, a file per type;
- engine.py: the actions, simulated or run as jobs;
- services.py: what OmniaCLI lends a type that asks for it (needs);
- routes.py: the pages and the API, the same for every type.

Only registry.py names a type: a new one changes nothing here.
"""
