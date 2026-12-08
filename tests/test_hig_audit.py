"""The findings of the UI audit against Apple's HIG (docs/ux/AUDIT-apple-hig-2026-12-07.md), one test each: what the
template or its script must now say. The behaviour of the scripts was also driven with Playwright headless against a
panel of this tree; these tests keep the code that does it."""
import re
from pathlib import Path

from tests.test_app import AUTH, client  # noqa: F401 (client: the fixture of the pages)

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


# SRV-04, ACC-06, SHL-03 (and BKP-07 in part): the banners of an outcome filled after a fetch said nothing to a screen
# reader. Every error box of the pages (a .banner or an .error with an id …error) is role=alert, the success ones status
ERROR_BOX = re.compile(r'<(?:div|p)\b[^>]*\bid="[\w-]*error"[^>]*>')


def test_srv04_acc06_every_error_box_is_an_alert():
    silent = [f"{path.name}: {tag}" for path in sorted(TEMPLATES.glob("*.html"))
              for tag in ERROR_BOX.findall(path.read_text(encoding="utf-8"))
              if re.search(r'class="[^"]*\b(?:banner|error)\b', tag) and 'role="alert"' not in tag]
    assert not silent, "\n".join(silent)
    for name in ("server_form.html", "users.html", "links.html", "account.html", "workspace.html", "workspaces.html", "options.html"):
        assert re.search(r'<div id="error" class="banner" role="alert"', template(name)), name
    assert '<div id="done" class="banner ok" role="status" hidden>' in template("account.html")


def test_shl03_the_options_say_their_outcome_where_it_is_seen():
    text = template("options.html")
    assert '<span id="saved" class="status success" role="status"' in text
    assert '<div id="error" class="banner" role="alert" tabindex="-1" hidden></div>' in text
    assert "  box.hidden = false;\n  // Save is at the bottom" in text and "  box.focus();\n});" in text


# SRV-05: the options of odoo.conf on the instance's Settings had no name, their twin table had one
def test_srv05_the_odoo_options_are_named_and_described():
    text = template("server.html")
    assert ('input.setAttribute("aria-label", o.name);\n      if (o.help) { help.id = "oc-help-" + o.name; '
            'input.setAttribute("aria-describedby", help.id); }') in text


# BKP-13: the zip to restore was a «Choose file» without a name
def test_bkp13_the_file_to_restore_is_named():
    assert '<input type="file" id="restore-file" aria-labelledby="restore-source-label"' in template("_restore_dialog.html")


# SHL-02: under 992 px the brand's name is hidden and the logo's alt was empty: the link home had no name
async def test_shl02_the_link_home_has_a_name(client):
    page = (await client.get("/", headers={"Authorization": AUTH})).text
    assert re.search(r'<a class="brand" href="/" aria-label="[^"]+"><img', page)


# SRV-08, BKP-11, ACC-11, SHL-04: a failed request said «409», «Errore 500», «HTTP 502» or «Failed to fetch». One helper
# of base.html says a sentence for each case, with its remedy; the server's own words first
def test_the_failure_sentences_are_one_helper_of_base():
    text = template("base.html")
    for name in ("window.omniaFailText = (resp, data) =>", "window.omniaFailShow = (box, resp, data) =>",
                 "window.omniaJson = (resp) =>", "window.omniaErrorText = (e) =>"):
        assert name in text
    assert "{401: F.login, 403: F.role, 404: F.gone, 409: F.busy, 413: F.big}[status]" in text
    assert "(status >= 500 ? F.server : F.refused" in text


BARE_STATUS = re.compile(r'(?:T\.error \+ " "|_\("Error"\) \| tojson \}\} \+ " " \+ resp\.status|errorText\(|'
                         r'T\.error\.replace\("\{status\}"|\|\| "HTTP " \+ resp\.status|\|\| resp\.status\)|String\(resp\.status\))')


def test_srv08_bkp11_acc11_shl04_no_bare_status_where_the_audit_found_it():
    for name in ("index.html", "backups.html", "_backup_dialog.html", "_restore_dialog.html", "_upload.html", "links.html",
                 "users.html", "account.html", "workspaces.html", "options.html", "server_form.html", "server.html"):
        found = BARE_STATUS.findall(template(name))
        assert not found, (name, found)
    assert "if (!resp || !resp.ok) { omniaSay(omniaFailText(resp, data)); return; }" in template("index.html")


# SRV-07: an HTML answer (a proxy's 502) broke resp.json() and the page said «Unexpected token '<'»
def test_srv07_the_instance_tabs_read_a_body_that_is_no_json():
    text = template("server.html")
    assert not re.search(r"= await resp\.json\(\);\n\s*if \(!resp\.ok\) throw", text)
    assert text.count("= await omniaJson(resp);\n") >= 7
    for raw in ('"{error}", e.message', "{error: e.message}", "{why: e.message}", "{detail: e.message}"):
        assert raw not in text, raw


# SRV-03: the save of the server form had no catch: a network's fall left its buttons off and said nothing
def test_srv03_the_save_comes_back_from_a_network_fall():
    text = template("server_form.html")
    save = text[text.index('fetch("{{ prefix }}/api/servers/save"'):]
    assert save.index("}).catch(() => null);") < save.index('b.disabled = false;') < save.index("if (!resp) { showError(omniaFailText(null)); return; }")


# BKP-10: post() of the panel's own backup had no catch: the buttons stayed off and #cb-error empty
def test_bkp10_the_panel_backup_says_a_panel_that_does_not_answer():
    text = template("central_backup.html")
    assert "body: JSON.stringify(body || {})}).catch(() => null);" in text
    assert "if (!resp || !resp.ok) omniaFailShow(error, resp, data);" in text and "return {ok: !!resp && resp.ok, data};" in text


# BKP-03: a job page whose /api/jobs did not answer stayed on «Running…» in silence; BKP-04: the steps read aloud every
# 1.5 s, the bar no progressbar
def test_bkp03_bkp04_the_job_page_says_when_it_gets_no_news_and_reads_its_steps_once():
    text = template("job.html")
    assert '<p class="warn-line" id="job-unreachable" hidden></p>' in text
    assert "} catch (e) { unreachable(true); setTimeout(poll, 5000); return; }\n    unreachable(false);" in text
    assert "if (++failures < 2) return;" in text
    assert '<div class="steps" id="steps" hidden></div>' in text
    assert 'bar.setAttribute("role", "progressbar"); bar.setAttribute("aria-label", s.label);' in text
    assert 'document.getElementById("job-step-said").textContent' in text
    # the line and the step said are in #job-state, the page's role=status
    state = text[text.index('<div class="job-state" id="job-state"'):]
    assert state.index('id="job-unreachable"') < state.index('id="job-step-said"') < state.index("{# the steps of a job")


# BKP-09: the list of the backups of the restore dialog was empty and mute while read, when empty, when unreadable
def test_bkp09_the_restore_list_says_what_it_is_doing():
    text = template("_restore_dialog.html")
    assert '<p class="muted" id="restore-backups-said" role="status"' in text
    assert 'said.textContent = T.reading.replace("{key}", key);' in text
    assert "(target.upload ? T.noneUpload : T.none).replace(\"{key}\", key)" in text
    assert "if (!resp || !resp.ok) errorBox.textContent = omniaFailText(resp, data);" in text


# ACC-02, ACC-03, ACC-04, ACC-14: the form of a workspace
async def test_acc_the_workspace_form(client):
    page = (await client.get("/workspaces?new", headers={"Authorization": AUTH})).text
    # ACC-14: which one, or a new one, in the title and the heading
    assert "<title>New workspace · " in page and "<h1>New workspace</h1>" in page
    # ACC-03: the name has a visible label; every label of the form its for, no field named by a placeholder only
    form = page[page.index('<template id="ws-template">'):page.index("</template>", page.index('<template id="ws-template">'))]
    assert '<label for="ws-name">Name</label>' in form
    assert not re.search(r"<label>(?!<input)", form), "a label without for"
    # ACC-04: the servers boxes, the users no textarea (UX-007 §4.4 E: managed on the workspace's page)
    assert '<div class="servers" role="group" aria-labelledby="ws-servers-label"></div>' in form
    assert "<textarea" in form and 'class="members' not in form and 'class="servers mono"' not in form
    assert 'const all = [], SERVERS = ["srv"];' in page.replace("\n", " ")
    # ACC-02: Cancel on a new one, Delete… with its name typed on one that exists
    text = template("workspaces.html")
    assert 'field("remove").textContent = {{ _("Cancel") | tojson }};\n      field("remove").classList.remove("danger");' in text
    assert "await omniaTypeName({{ _(\"Delete workspace {name}?" in text
    edit = (await client.get("/workspaces?edit=acme", headers={"Authorization": AUTH})).text
    assert "<title>Limits and disk · acme · " in edit


# ACC-05: that the two new passwords match was said only at the submit, in the banner at the top
def test_acc05_the_second_password_says_it_differs_under_itself():
    account = template("account.html")
    assert 'again.addEventListener("blur", () => { if (again.value && differ()) omniaFieldError(again, DIFFER, false); });' in account
    assert "if (differ()) { omniaFieldError(again, DIFFER); return; }" in account
    invite = template("invite.html")
    assert '<p class="error" id="again-error" role="alert" hidden>' in invite
    assert 'again.setAttribute("aria-invalid", "true"); again.setAttribute("aria-describedby", note.id);' in invite
    assert "event.preventDefault(); show(true); again.focus();" in invite


# ACC-07: every cell of the links' states was role=status and all tried at the opening: two announcements a row
def test_acc07_only_a_try_pressed_is_said():
    text = template("links.html")
    assert '<td class="link-state" role="status">' not in text and '<td class="link-state">' in text
    assert '<p class="visually-hidden" id="link-said" role="status"></p>' in text
    assert 'row.querySelector("[data-test]").onclick = () => tryLink(row, true);' in text and "    tryLink(row);\n" in text


# ACC-09: IT/EN of the login, the invitation and the second step's link about 26 px high, at the touch too
def test_acc09_the_language_buttons_are_a_target():
    for name in ("login.html", "invite.html", "second_factor_link.html"):
        assert ".lang-switch a { display: inline-flex; align-items: center; min-height: var(--control-h-sm);" in template(name), name


# ACC-10: the servers of a token were a text of names separated by commas
async def test_acc10_the_servers_of_a_token_are_boxes(client):
    page = (await client.get("/users", headers={"Authorization": AUTH})).text
    assert '<div data-for-token class="server-boxes" id="id-servers" role="group" aria-labelledby="id-servers-label"\n' in page
    assert '<input type="checkbox" data-server value="srv">' in page and 'id="id-server-names"' not in page
    assert "server_boxes(\"id-servers\", servers)" in template("workspace.html")
    base = template("base.html")
    assert 'window.omniaServerBoxes = (group) => {' in base
    assert 'get: () => (all.checked ? "" : boxes().filter((b) => b.checked).map((b) => b.value).join(", ")),' in base


# SHL-05: no way past the bar; SHL-07: the places of the bar under 44 px at the touch; SHL-09: a press not seen;
# SHL-14: .addon outside the canon's mono
async def test_shl_the_shell(client):
    page = (await client.get("/", headers={"Authorization": AUTH})).text
    assert page.index('<a class="skip-link" href="#main">') < page.index('class="side')
    assert '<main id="main" tabindex="-1">' in page
    base = template("base.html")
    assert ".nav-link { display: flex; align-items: center; min-height: var(--control-h);" in base
    assert "min-height: var(--control-h); color: var(--side-text); text-decoration: none; }" in base
    assert "@media (pointer: coarse) { summary { min-height: var(--control-h-sm); } }" in base
    assert 'button:active:not(:disabled), .button:active:not([aria-disabled="true"]) { filter: brightness(.92); }' in base
    assert ".addon { display: block; padding: 2px 0; font-family: var(--mono);" in base


# SHL-08: the bell's level only in an icon's shape, «new» only in a dot and the bold, the critical not in its name
# SHL-12: a bell that could not be read said nothing
def test_shl08_shl12_the_bell():
    base = template("base.html")
    assert 'triangle-alert", 16, mark.title));' in base
    assert 'word.textContent = B.fresh + ": "' in base
    assert "fill(B.withCritical, {text: said})" in base
    assert 'if (!resp.ok) throw new Error(String(resp.status));' in base
    assert 'if (!data) foot.replaceChildren(B.unread + " · ", map);' in base


# SRV-02 / SHL-06: a failed job's notice went by itself after 30 s; SHL-11: the tab of the Dashboard said only the brand
def test_srv02_shl11_the_dashboard():
    text = template("index.html")
    assert "ok ? 10000 : 30000" not in text
    assert 'if (ok) setTimeout(() => { box.classList.add("toast-out");' in text
    assert "{% block title %}" in text


# SHL-15: a refused connection and an untrusted certificate shown as Python's raw text
def test_shl15_the_link_error_says_the_cause():
    text = template("link_error.html")
    assert '{% set refused = "Errno 111" in raw or "onnection refused" in raw %}' in text
    assert "Nothing answers at {url}" in text and "The certificate of {url} is not trusted" in text
    assert '<details class="muted"><summary>{{ _("Technical details") }}</summary><pre class="mono">{{ raw }}</pre></details>' in text


# SRV-09 / BKP-08: a search that found nothing left a table of headings only
def test_srv09_bkp08_a_search_that_finds_nothing_says_so():
    for name, key in (("instances.html", "inst"), ("backups.html", "bk")):
        text = template(name)
        assert f'<p class="muted list-empty" id="{key}-none" role="status" hidden>' in text, name
        assert "none.hidden = !(words.length && all.length && !shown.length);" in text, name
        assert f'document.getElementById("{key}-none-clear").addEventListener("click", () => {{ search.value = ""; page = 0; draw(); search.focus(); }});' in text, name


# BKP-07: a refused delete wrote over the counts and filters of the head
def test_bkp07_a_refused_delete_has_its_own_alert():
    text = template("backups.html")
    assert '<div id="bk-error" class="banner" role="alert" hidden></div>' in text
    assert "counts.textContent = data.error || data.detail || T.refused" not in text
    assert 'omniaFailShow(document.getElementById("bk-error"), resp, data); return; }' in text


# SRV-10: the repository's error only in Last commit, hidden on a phone
def test_srv10_the_repository_error_on_a_phone():
    assert '{% if rs.error %}<br><span class="error show-sm">{{ tr(rs.error) }}</span>{% endif %}</td>' in template("server.html")
    assert ".show-sm { display: none; } @media (max-width: 767.98px) { .show-sm { display: inline; } }" in template("base.html")


# SRV-12: a generic «Loading…» where the panel reads something
def test_srv12_what_is_read_is_named():
    for name in ("instances.html", "backups.html", "index.html", "disks.html"):
        assert '{{ _("Loading…") }}' not in template(name), name
    server = template("server.html")
    assert '<p class="muted" data-skeleton="3">{{ _("Reading the backups…") }}</p>' in server
    assert 'body.setAttribute("aria-busy", "true");' in server
    assert 'data-skeleton="2">{{ _("Reading the disks…") }}' in template("index.html")


# SRV-13: Rename and Copy from link open a dialog without «…»; SRV-15: an actions column with an empty heading
def test_srv13_srv15_labels():
    index = template("index.html")
    assert '{{ _("Rename…") }}</button>' in index and 'button.textContent.trim().replace(/…$/, "")' in index
    assert template("server.html").count('{{ _("Copy from link…") }}</button>') == 2
    assert '<th scope="col" class="hide-sm"><span class="visually-hidden">{{ _("Actions") }}</span></th>' in template("instances.html")
    assert '<th scope="col"><span class="visually-hidden">{{ _("Actions") }}</span></th></tr>' in template("server.html")


# BKP-14: the jobs' Search was the primary; BKP-15: the production's badge in the green of a success
def test_bkp14_bkp15():
    jobs = template("jobs.html")
    assert 'class="primary" title="{{ _(\'Shows the jobs' not in jobs and "aria-label=\"{{ _('Search the jobs') }}\"" in jobs
    envs = template("_environments.html")
    assert '<span class="badge ok" title="{{ _(\'The instance its users work on\') }}">' not in envs
    assert '<span class="role production" title="{{ _(\'The instance its users work on\') }}">{{ icon("production") }}' in envs


# review of the branch: «All the servers» off with no server ticked saved a token for every server (the server reads
# "" so); a box added for a gone server stayed for the next token; a restore's network failure said «Failed to fetch»
def test_review_server_boxes_and_restore():
    base = template("base.html")
    assert 'all.setCustomValidity(!all.checked && !boxes().some((b) => b.checked) ? group.dataset.none || "" : "");' in base
    assert 'for (const b of group.querySelectorAll("[data-extra]")) b.remove();' in base
    assert "data-none=\"{{ _('Choose at least one server, or All the servers') }}\"" in template("_icons.html")
    assert "errorBox.textContent = e.message" not in template("_restore_dialog.html")


# follow-up of SRV-07 / SRV-08 (Carlo, 08/12): a failed fetch with no message of the server said only «Rifiutato»; it
# now says what omniaFailText (base.html) makes of the HTTP status, with what to do
def test_a_refusal_with_no_message_says_what_to_do():
    bare = re.compile(r"""\b\w+\.error \|\| \w+\.detail \|\| (?:[A-Za-z]+\.refused\b|\{\{ _\("Refused"\) \| tojson \}\})""")
    for path in sorted(TEMPLATES.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        assert not bare.search(text), f"{path.name}: a bare «Refused» after .error || .detail"
        # a «refused» sentence of a script's texts nobody reads any more is not kept
        for entry in re.finditer(r"""\brefused: \{\{ _\("(?:Refused|The \w+ was refused)\.?"\)""", text):
            assert re.search(r"\b[A-Z]+\.refused\b", text.replace("F.refused", "")), f"{path.name}: refused: unused"
    # the helper itself keeps the server's words first and handles no answer at all
    base = template("base.html")
    assert "window.omniaFailText = (resp, data) => {" in base and "data.error ||" in base
    assert template("server.html").count("omniaFailText(") >= 20


def test_an_ok_answer_without_what_was_asked_is_not_said_refused():
    """Review of 08/12/2026: a 200 without the job or plan the page waited for said «refused (HTTP 200)»;
    the list of uploaded modules wrote an undeclared global resp."""
    base = template("base.html")
    assert "if (resp.ok) return F.server;" in base
    assert base.index("if (resp.ok) return F.server;") < base.index("F.refused.replace")
    assert "      const resp = await fetch(`${api}/modules/uploaded`" in template("_module_upload.html")


def test_a_failed_upload_keeps_its_words_and_says_a_lost_connection():
    """lab1, 08/12/2026: with the connection lost, «Carica un backup» showed nothing: upReady() in the finally
    cleared the error just written, and the browser's «Failed to fetch» was not words for a person. With one
    machine only, the empty box of the hidden Server row shifted every field of the grid."""
    page = template("backups.html")
    assert "function upReady(keepError = false)" in page
    assert 'else if (!upAbort && !keepError) upError.textContent = "";' in page
    assert "upReady(true);" in page
    assert "e instanceof TypeError ? omniaFailText(null, null)" in page
    assert '$("up-machine-label").hidden = upMachine.parentElement.hidden = upTargets.length < 2;' in page
