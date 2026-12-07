"""The findings of the UI audit against Apple's HIG (docs/ux/AUDIT-apple-hig-2026-12-07.md), one test each: what the
template or its script must now say. The behaviour of the scripts was also driven with Playwright headless against a
panel of this tree; these tests keep the code that does it."""
import re
from pathlib import Path

TEMPLATES = Path(__file__).parent.parent / "omniacli" / "templates"


def template(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


# BKP-01: X and Esc closed the restore dialog during the upload, and the restore (drop the database) started after it
def test_bkp01_closing_the_restore_dialog_stops_the_restore():
    text = template("_restore_dialog.html")
    assert 'dialog.addEventListener("close", () => { closed = true; if (sending) sending.abort(); });' in text
    # checked after the upload and before the POST that drops the database
    upload, check, post = text.index("backup = await upload(file);"), text.index("if (closed) return;"), text.index("await fetch(target.url")
    assert upload < check < post
    # every opening starts not closed
    assert "closed = false;\n      dialog.showModal();" in text


# ACC-01 / SHL-01: a destructive question with no name to type started with the focus on its red button
def test_acc01_a_destructive_question_starts_on_cancel():
    text = template("base.html")
    assert "(name ? input : labels.danger && labels.cancel ? cancel : go).focus();" in text
    assert "(name ? input : go).focus();" not in text
