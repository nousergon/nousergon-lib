"""Files that a program on the host reads, checked by that program before they merge: nginx for a host's sites, cloud-init
for its first boot. `host_deploy check-repository` calls it for the files its settings name.

A site may name what only its host has. The certificates, log files and ports below 1024 that it names are replaced by ones
that the check makes, and files that it includes count as empty: name those of the repository in the settings instead.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path

from nousergon_lib.host_release import Refused

__all__ = ["check_first_boot", "check_sites", "missing_program"]

Run = Callable[[Sequence[str]], str]
_CERTIFICATE = r"\w*ssl_\w*certificate(?:_key)?"
_PATHS = ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")


def missing_program(name: str) -> bool:
    """Whether a program is missing here. In CI that is an error, because the check would pass without looking."""
    if shutil.which(name):
        return False
    if os.environ.get("CI"):
        raise Refused(f"{name} is not installed, so the files it reads cannot be checked")
    print(f"::warning::{name} is not installed here, so CI checks the files it reads")
    return True


def check_sites(files: Sequence[Path], scratch: Path, run: Run) -> None:
    """Load all sites into one nginx, in the given order, as their host does. A refusal names the file and the line."""
    if not files or missing_program("nginx"):
        return
    pem, log = scratch / "certificate.pem", scratch / "site.log"
    request = "openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=check"
    _ = run([*request.split(), "-keyout", str(pem), "-out", f"{pem}.crt"])
    _ = pem.write_text(pem.read_text() + Path(f"{pem}.crt").read_text())
    lines = [f"{path}_temp_path {scratch / path};" for path in _PATHS]
    for number, file in enumerate(files):
        # Only the path is replaced, never what follows it: a missing `;` must still be refused.
        text = file.read_text(encoding="utf-8")
        for directive, own in ((r"include", "/dev/null"), (_CERTIFICATE, pem), (r"(?:access|error)_log", log)):
            text = re.sub(rf"\b({directive}\s+)/[^\s;]*", rf"\g<1>{own}", text)
        text = re.sub(
            r"(\blisten\s+(?:[^\s;]*:)?)(\d{1,3})(?=[\s;])", lambda port: f"{port[1]}{int(port[2]) + 20000}", text
        )
        copy = scratch / "+".join((str(number), *file.parts[-2:]))
        _ = copy.write_text(text, encoding="utf-8")
        lines.append(f"include {copy};")
    main = scratch / "nginx.conf"
    _ = main.write_text(
        f"pid {scratch / 'nginx.pid'};\nevents {{}}\nhttp {{\n" + "\n".join(lines) + "\n}\n", encoding="utf-8"
    )
    _ = run(["nginx", "-t", "-q", "-e", str(log), "-c", str(main)])


def check_first_boot(files: Sequence[Path], scratch: Path, run: Run) -> None:
    """Check cloud-config files against cloud-init's schema. In an OpenTofu template, `x` stands for every `${...}`."""
    if not files or missing_program("cloud-init"):
        return
    for number, file in enumerate(files):
        copy = scratch / f"first-boot-{number}.yaml"
        _ = copy.write_text(re.sub(r"(?<!\$)\$\{[^}]*\}", "x", file.read_text(encoding="utf-8")), encoding="utf-8")
        if "Valid" not in run(["cloud-init", "schema", "--config-file", str(copy)]):  # it exits 0 without jsonschema
            raise Refused(f"cloud-init did not check {file.name}")
