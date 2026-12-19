"""A recipe's step in the desktop session of a Windows machine
(desktopstep.py): the files written, the order of the commands, the
option read and written back."""

import pytest
import yaml

from omniacli import builds, buildsources, desktopstep
from omniacli.config import ConfigError

from .test_build_jobs import SAVE
from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

PLACES = buildsources.places("mc tests", "W")


def test_a_step_line_is_quoted_for_cmd():
    assert desktopstep.quote("C:\\x\\pytest.exe") == "C:\\x\\pytest.exe"
    assert desktopstep.quote("W:\\mc tests\\a b") == '"W:\\mc tests\\a b"'
    assert desktopstep.quote("50%") == "50%%"
    assert desktopstep.quote('say "hi" now') == '"say \\"hi\\" now"'
    assert desktopstep.quote("C:\\a b\\") == '"C:\\a b\\\\"'
    assert desktopstep.task_name("mc tests/x", 2) == "omniacli_mc_tests_x_step2"


def test_the_files_of_a_desktop_step():
    step = desktopstep.step_bat(1, PLACES, "omniacli-builds", "W", "C:\\venv\\python.exe",
                                ["-m", "pytest", "W:\\mc tests\\src"], {"MC": "100%", "OMNIA_BUILD_VERSION": "2026.1.7"})
    text = step.decode()
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    lines = text.split("\r\n")
    here = "W:\\mc tests\\work\\.desktop"
    assert lines[1] == "if not exist W:\\ net use W: \\\\VBoxSvr\\omniacli-builds >nul"
    assert 'set "MC=100%%"' in lines and 'set "OMNIA_BUILD_VERSION=2026.1.7"' in lines
    assert f'call :body > "{here}\\step1.log" 2>&1' in lines
    assert f'> "{here}\\step1.status" echo EXIT %STEP_EXIT%' in lines
    assert 'C:\\venv\\python.exe -m pytest "W:\\mc tests\\src"' in lines
    assert any(line.startswith('start "" /b powershell.exe') and "-Wait 60" in line for line in lines)
    run = desktopstep.run_bat(1, PLACES, "omniacli-builds", "mc tests").decode().split("\r\n")
    create = next(line for line in run if line.startswith("schtasks /Create"))
    # a date in the past (never starts by itself), the console session, the account running it
    assert "/SC ONCE /SD 01/01/2020 /ST 00:00 /IT" in create and '/RU "%USERDOMAIN%\\%USERNAME%"' in create
    assert '/TR "\\\\VBoxSvr\\omniacli-builds\\mc tests\\work\\.desktop\\step1.bat"' in create
    assert "schtasks /Run /TN omniacli_mc_tests_step1 >nul" in run
    assert any("battery.ps1" in line for line in run)
    end = desktopstep.end_bat(1, "mc tests").decode()
    assert "schtasks /End /TN omniacli_mc_tests_step1" in end and "schtasks /Delete /F /TN omniacli_mc_tests_step1" in end
    assert b"AllowStartIfOnBatteries" in desktopstep.BATTERY_PS1
    assert b"-match '^\\s*&?OK\\s*$'" in desktopstep.WATCH_PS1


def test_the_desktop_option_is_read_and_written_back():
    build = builds.parse_build("t", {"build_on": ["b"], "repositories": {"a": {
        "url": "https://git.example.com/a.git", "branch": "2026"}},
        "steps": ["C:\\a.bat", {"script": "C:\\t.bat", "desktop": True}, {"script": "C:\\c.bat", "desktop": False}]})
    assert build.recipe.desktop_steps == [2]
    data = builds.to_dict(build)
    assert data["steps"][1] == {"script": "C:\\t.bat", "desktop": True} and "desktop" not in data["steps"][2]
    assert builds.parse_build("t", data) == build
    assert builds.linked_recipe(build, "b")["steps"][1]["desktop"] is True
    with pytest.raises(ConfigError, match="desktop is true or false"):
        builds.parse_build("t", {**data, "steps": [{"script": "C:\\t.bat", "desktop": "yes"}]})


async def test_a_desktop_step_runs_as_a_task_waited_for_in_the_machine(client, fake_vbox, tmp_path, monkeypatch):
    from .test_buildsources import remotes
    remotes(tmp_path, monkeypatch)
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret",
                          scripts={"C:\\Windows\\System32\\cmd.exe": {"output": "ok"}})
    fake_vbox(vms=data["vms"])
    resp = await client.post(SAVE, headers=auth(), json={
        "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "uomnia", "guest_password": "s3cret"})
    assert resp.status_code == 200, resp.text
    client.settings.builds_file.write_text(yaml.safe_dump({"ui-tests": {
        "build_on": ["builder"], "type": "test",
        "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026"}},
        "env": {"WHERE": "{output}"},
        "steps": [{"script": "C:\\Windows\\System32\\cmd.exe", "args": ["/c", "{sources}\\api\\t.bat"],
                   "label": "ui", "desktop": True, "timeout": 900}]}}))
    data = await wait_job(client, (await client.post("/api/builds/ui-tests/run", headers=auth(),
                                                     json={"kind": "production"})).json()["job"])
    assert data["status"] == "success", "\n".join(data["lines"])
    assert any("--- step 1: ui (in the desktop session)" in line for line in data["lines"])
    here = "W:\\ui-tests\\work\\.desktop"
    ran = fake_vbox()["vms"][0]["ran"]
    assert ran[1:] == [["C:\\Windows\\System32\\cmd.exe", "/c", f"{here}\\console.bat"],
                       ["C:\\Windows\\System32\\cmd.exe", "/c", f"{here}\\run1.bat"],
                       ["C:\\Windows\\System32\\cmd.exe", "/c", f"{here}\\end1.bat"]]
    folder = client.settings.builds_dir / "vm" / "ui-tests" / "work" / ".desktop"
    step = (folder / "step1.bat").read_bytes().decode()
    assert 'set "WHERE=W:\\ui-tests\\output"' in step and "C:\\Windows\\System32\\cmd.exe /c W:\\ui-tests\\sources\\api\\t.bat" in step
    assert {p.name for p in folder.iterdir()} >= {"console.bat", "battery.ps1", "watch.ps1", "run1.bat", "end1.bat"}
