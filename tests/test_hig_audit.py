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


# SRV-01: the labels of the server form named no field (no for, no id), and a click on one reached nothing
def test_srv01_every_label_of_the_server_form_names_its_field():
    text = template("server_form.html")
    assert "function nameFields(box, role) {" in text
    for line in ("label.htmlFor = input.id;", 'input.setAttribute("aria-describedby", help.id);'):
        assert line in text
    # after the plugin's fields are drawn (the box's opening and a change of type): the core's and the plugin's
    assert "  processFields(box);\n  nameFields(box, role);\n}" in text


# SRV-06: the cells of the repositories had no name; SRV-15: their column of buttons an empty header
def test_srv06_the_repository_cells_say_their_column_and_row():
    text = template("server_form.html")
    assert 'input.setAttribute("aria-label", {{ _("{column} of repository {n}") | tojson }}' in text
    assert "del.onclick = () => { tr.remove(); nameRepos(tbody); };" in text
    assert '<th scope="col"><span class="visually-hidden">{{ _("Actions") }}</span></th>' in text
    assert ".visually-hidden, .reading-quiet:not(.reading-slow) { position: absolute;" in template("base.html")


# BKP-02: only Close stopped the upload of «Upload a backup»; its X and Esc closed the dialog and the upload went on
def test_bkp02_closing_the_upload_dialog_stops_the_upload():
    text = template("backups.html")
    assert 'upDialog.addEventListener("close", () => { if (upAbort) upAbort.abort(); });' in text
    assert '$("up-cancel").addEventListener("click", () => upDialog.close());' in text


# BKP-06: Cancel and Close stood before the button that does it, against UX-017 §5.5
def test_bkp06_the_go_button_comes_before_cancel():
    text = template("backups.html")
    assert text.index('id="fb-create"') < text.index('id="fb-cancel"')
    assert text.index('id="up-send"') < text.index('id="up-next"') < text.index('id="up-stop"') < text.index('id="up-cancel"')
