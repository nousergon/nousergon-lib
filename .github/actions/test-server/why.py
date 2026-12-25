"""What a product said that refused to install. $1 is its config.yaml."""

import pathlib
import subprocess
import sys

import yaml

deploy = yaml.safe_load(pathlib.Path(sys.argv[1]).read_text())["deploy"]
releases = sorted((pathlib.Path(deploy["root"]) / "releases").glob("*"), key=lambda path: path.stat().st_mtime)
for argv in deploy.get("qualify", []) if releases else []:
    filled = [
        a.replace("{release}", str(releases[-1])).replace("{config}", str(releases[-1] / "config/config.yaml"))
        for a in argv
    ]
    done = subprocess.run(
        ["/usr/sbin/runuser", "-u", deploy["user"], "--", *filled], capture_output=True, text=True, check=False
    )
    print("qualify exited", done.returncode, (done.stdout + done.stderr)[-3000:])
# A health command that starts a unit fails with that unit's own words.
started = [
    argv[-1] for argv in deploy.get("health", {}).get("commands", []) if "systemctl" in argv[0] and "start" in argv
]
for unit in [*deploy.get("workers", []), *started]:
    print(
        subprocess.run(
            ["/usr/bin/journalctl", "-b", "-o", "cat", "-n", "40", "-u", unit],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    )
