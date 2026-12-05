"""Start the packaged viewer in a terminal when launched from the desktop."""

import os
import shutil
import subprocess

CHILD = "SPAS_TUI_TERMINAL_CHILD"


def launch_terminal(executable, args):
    wayland = os.environ.get("WAYLAND_DISPLAY")
    display = os.environ.get("DISPLAY")
    if os.environ.get(CHILD) or not (wayland or display):
        return False

    env = os.environ.copy()
    # The system terminal needs its own libraries. The new bundle extracts itself again.
    library_path = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if library_path is None:
        env.pop("LD_LIBRARY_PATH", None)
    else:
        env["LD_LIBRARY_PATH"] = library_path
    env[CHILD] = "1"
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

    terminals = [
        ("xdg-terminal-exec", ()),
        ("foot", ("-T", "СПАС")) if wayland else ("xterm", ("-T", "СПАС", "-e")),
        ("gnome-terminal", ("--title=СПАС", "--")),
        ("konsole", ("-e",)),
        ("alacritty", ("-T", "СПАС", "-e")),
    ]
    for name, options in terminals:
        terminal = shutil.which(name)
        if terminal:
            try:
                subprocess.Popen(
                    [terminal, *options, executable, *args],
                    env=env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError:
                continue
    return False
