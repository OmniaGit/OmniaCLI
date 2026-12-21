# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A posted value as its plugin_api.Field wants it: the same for a plugin's
action, a backup's dialog and the action of an object."""

from __future__ import annotations

import re

from .plugin_api import ActionRefused

# a value of a checklist field (backup_fields): a name, schema.table.column
CHECKLIST_VALUE = re.compile(r"[A-Za-z0-9_.$:-]{1,200}")


def field_value(field, raw):
    """A posted parameter as its Field's kind wants it (a form posts text,
    a dialog's script JSON); ActionRefused when it cannot be one."""
    if field.kind == "checkbox":
        return raw not in (None, False, "", "0", "false", "off")
    if field.kind == "checklist":
        # the values ticked: a list (JSON), or one text of them separated by
        # commas (a form); not posted: None, nobody chose
        if raw is None:
            return None
        items = raw if isinstance(raw, list) else str(raw).split(",")
        values = [str(v).strip() for v in items if str(v).strip()]
        if field.choices:
            # the rows are the field's own: a value is one of them
            known = {str(value) for value, _ in field.choices}
            bad = [v for v in values if v not in known]
        else:
            bad = [v for v in values if not CHECKLIST_VALUE.fullmatch(v)]
        if bad:
            raise ActionRefused(f"{field.label}: {', '.join(bad)} is not a value of the list")
        return values
    if raw is None:
        # not posted (a script that leaves it out): its default
        raw = field.default
    text = "" if raw is None else str(raw).strip()
    if field.kind == "number":
        if text == "":
            if field.required:
                raise ActionRefused(f"{field.label}: a number is required")
            return None
        try:
            return int(text)
        except ValueError:
            raise ActionRefused(f"{field.label}: {text!r} is not a whole number") from None
    if field.required and not text:
        raise ActionRefused(f"{field.label} is required")
    if field.kind == "select" and text and text not in [str(value) for value, _ in field.choices]:
        raise ActionRefused(f"{field.label}: {text!r} is not one of the choices")
    return text
