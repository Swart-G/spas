import os
from subprocess import DEVNULL
from unittest.mock import Mock

from apps.incident_tui import terminal


def test_desktop_open_restarts_bundle_with_system_libraries(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "test-display")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/bundle:/system/libraries")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/system/libraries")
    monkeypatch.delenv(terminal.CHILD, raising=False)
    monkeypatch.setattr(
        terminal.shutil, "which", lambda name: "/usr/bin/foot" if name == "foot" else None
    )
    spawn = Mock()
    monkeypatch.setattr(terminal.subprocess, "Popen", spawn)

    assert terminal.launch_terminal("/my project/spas-tui", ["--fixture"])
    (argv,) = spawn.call_args.args
    settings = spawn.call_args.kwargs
    assert argv == ["/usr/bin/foot", "-T", "СПАС", "/my project/spas-tui", "--fixture"]
    assert settings["stdin"] == settings["stdout"] == settings["stderr"] == DEVNULL
    assert settings["start_new_session"]
    assert settings["env"]["LD_LIBRARY_PATH"] == "/system/libraries"
    assert settings["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert settings["env"][terminal.CHILD] == "1"
    assert os.environ["LD_LIBRARY_PATH"] == "/tmp/bundle:/system/libraries"


def test_terminal_child_does_not_open_another_terminal(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "test-display")
    monkeypatch.setenv(terminal.CHILD, "1")
    assert not terminal.launch_terminal("/path/spas-tui", [])
