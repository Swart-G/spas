"""Build the standalone Linux executable next to compose.mvp.yaml."""

import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    if sys.platform != "linux":
        raise SystemExit("Use Linux to build the SPAS terminal executable.")
    project = Path(__file__).resolve().parents[2]
    build = project / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="spas-tui-", dir=build) as temp:
        staging = Path(temp)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--onefile",
                "--noupx",
                "--name",
                "spas-tui",
                "--paths",
                str(project),
                "--distpath",
                str(staging / "dist"),
                "--workpath",
                str(staging / "work"),
                "--specpath",
                str(staging),
                str(project / "apps" / "incident_tui" / "__main__.py"),
            ],
            cwd=project,
            check=True,
        )
        output = project / "spas-tui"
        (staging / "dist" / "spas-tui").replace(output)
        print(output)


if __name__ == "__main__":
    main()
