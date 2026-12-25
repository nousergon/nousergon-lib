"""Each test is named for the wrong answer it prevents. All names and paths are invented."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from nousergon_lib import retired_uses
from nousergon_lib.fleet_check_result import ALLOW_TEST_WRITES_ENV
from nousergon_lib.run_check import ATTENTION_EXIT

CLEAN = "[Service]\nExecStart=/opt/widgets/current/venv/bin/widgets\n"
OLD = "[Service]\nExecStart=/srv/old-home/run.sh\n"


class Host:
    """A made-up host: the files are real, and systemctl answers from what was put here."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.blocks: dict[str, str] = {}
        self.config = root / "config.yaml"
        _ = self.config.write_text(
            "check_id: retired-uses\nbucket: example-bucket\ncadence_minutes: 1440\ngrace_minutes: 120\n"
            f"names: [old-home]\nreleases: ['{root}/opt/*/releases/*']\n")
        _ = self.write("cgroup/cgroup.controllers", "cpu memory\n")
        _ = self.write("proc/1/cmdline", "/sbin/init\0")
        monkeypatch.setattr(retired_uses, "CGROUPS", root / "cgroup")
        monkeypatch.setattr(retired_uses, "PROCESSES", root / "proc")
        monkeypatch.setattr(retired_uses, "run_command", self.systemctl)

    def systemctl(self, argv: Sequence[str]) -> str:
        if argv[1] == "list-units":
            return "".join(f"{name} loaded active running A description\n" for name in self.blocks)
        return "\n".join(self.blocks[name] for name in argv[argv.index("--") + 1:])

    def write(self, path: str, text: str) -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_text(text)
        return file

    def unit(self, name: str, text: str, *, moved: bool, drop_in: str = "", process: str = "") -> None:
        """A moved unit is a link into a release, as the deployer installs it."""
        etc = self.root / "etc" / name
        if moved:
            etc.parent.mkdir(exist_ok=True)
            etc.symlink_to(self.write(f"opt/widgets/releases/1/systemd/{name}", text))
        else:
            _ = self.write(f"etc/{name}", text)
        added = str(self.write(f"etc/{name}.d/local.conf", drop_in)) if drop_in else ""
        group = ""
        if process:
            group = f"/system.slice/{name}"
            _ = self.write(f"cgroup{group}/cgroup.procs", "41\n42\n")  # 41 has ended
            _ = self.write("proc/42/cmdline", process)
        of_service = f"ControlGroup={group}\n" if name.endswith(".service") else ""  # as systemd answers
        self.blocks[name] = f"{of_service}Id={name}\nFragmentPath={etc}\nDropInPaths={added}\n"

    def check(self) -> tuple[int, str, str]:
        """The exit status, the verdict and what it says."""
        with mock_aws():
            s3 = boto3.client("s3", region_name="us-east-1")
            _ = s3.create_bucket(Bucket="example-bucket")
            code = retired_uses.main(["--config", str(self.config), "--publish"])
            record = json.loads(s3.get_object(
                Bucket="example-bucket", Key="ops/checks/retired-uses/latest.json")["Body"].read())
        return code, record["status"], record["summary"]


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    monkeypatch.setenv(ALLOW_TEST_WRITES_ENV, "1")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "example")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    return Host(tmp_path, monkeypatch)


@pytest.mark.parametrize(("text", "drop_in", "process", "place"), [
    (OLD, "", "", "unit file: old-home"),
    (CLEAN, "[Service]\nEnvironment=DATA=/srv/old-home/x\n", "", "drop-in local.conf: old-home"),
    (CLEAN, "", "python\0/srv/old-home/job.py\0", "process: old-home"),
], ids=["a release that names it", "a drop-in from before the move", "a child that runs the old checkout"])
def test_a_moved_unit_that_still_uses_the_old_home_does_not_pass(
    host: Host, text: str, drop_in: str, process: str, place: str
) -> None:
    host.unit("widgets.service", text, moved=True, drop_in=drop_in, process=process)
    code, status, summary = host.check()
    assert (code, status) == (ATTENTION_EXIT, "attention")
    assert f"widgets.service ({place})" in summary


def test_a_moved_unit_whose_file_was_replaced_is_not_counted_among_the_others(host: Host) -> None:
    host.unit("widgets-deploy.timer", "[Timer]\nOnCalendar=daily\n", moved=True)
    for name in ("widgets.service", "widgets-slot@.service"):  # the release ships both
        _ = host.write(f"opt/widgets/releases/1/systemd/{name}", CLEAN)
    host.unit("widgets.service", CLEAN, moved=False)
    host.unit("widgets-slot@main.service", OLD, moved=False)
    code, status, summary = host.check()
    assert (code, status) == (ATTENTION_EXIT, "attention")
    assert "widgets.service (its file is not the release's)" in summary
    assert "widgets-slot@main.service (its file is not the release's, unit file: old-home)" in summary


def test_a_unit_that_has_not_moved_is_counted_and_raises_no_alarm(host: Host) -> None:
    host.unit("widgets.service", CLEAN + "# was /srv/old-home/run.sh\n", moved=True)
    host.unit("gadgets.service", OLD, moved=False)
    code, status, summary = host.check()
    assert (code, status) == (0, "ok")
    assert "others: 1 of 1 units use a retired repository; gadgets.service" in summary


def test_an_unreadable_unit_or_a_host_without_moved_units_is_not_ok(host: Host) -> None:
    host.unit("gadgets.service", CLEAN, moved=False)
    code, status, summary = host.check()
    assert (code, status) == (1, "error") and "no loaded unit comes from a release" in summary
    host.unit("widgets.service", CLEAN, moved=True)
    (host.root / "opt/widgets/releases/1/systemd/widgets.service").unlink()
    code, status, summary = host.check()
    assert (code, status) == (1, "error") and "widgets.service could not be read: FileNotFoundError" in summary


@pytest.mark.parametrize("sign", ["cgroup/cgroup.controllers", "proc/1/cmdline"], ids=["other control groups", "hidden processes"])
def test_a_host_whose_processes_cannot_be_seen_is_not_ok(host: Host, sign: str) -> None:
    host.unit("widgets.service", CLEAN, moved=True, process="python\0/srv/old-home/job.py\0")
    (host.root / sign).unlink()
    code, status, summary = host.check()
    assert (code, status) == (1, "error") and "FileNotFoundError" in summary


@pytest.mark.parametrize("place", ["cgroup/system.slice/widgets.service/cgroup.procs", "proc/42/cmdline"])
def test_a_process_that_may_not_be_read_makes_its_unit_unknown(
    host: Host, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    host.unit("widgets.service", CLEAN, moved=True, process="widgets\0")
    read = Path.read_bytes

    def refuse(path: Path) -> bytes:  # not chmod: a test may run as root
        if path == host.root / place:
            raise PermissionError(13, "Permission denied")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    code, status, summary = host.check()
    assert (code, status) == (1, "error") and "widgets.service could not be read: PermissionError" in summary
